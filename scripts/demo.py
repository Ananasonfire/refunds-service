import argparse
import json
import os
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
ORDER_ID = "6611f310-8f25-4334-a158-7fffc1b6c3e1"
BODY = b'{"amount_kopecks":70000,"reason_code":"DAMAGED_ITEM"}'


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def wait_until(check: Callable[[], bool], description: str, timeout: int = 30) -> None:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if check():
            return
        sleep(0.25)
    raise RuntimeError(f"Timed out waiting for {description}")


class Demo:
    def __init__(self) -> None:
        self.project = f"refunds-demo-{uuid4().hex[:12]}"
        self.env = os.environ | {
            "REFUNDS_API_PORT": "0",
            "REFUNDS_DB_PORT": "0",
            "REFUNDS_LEASE_SECONDS": "8",
            "REFUNDS_RETRY_MIN_SECONDS": "2",
            "REFUNDS_RETRY_MAX_SECONDS": "2",
            "REFUNDS_ESCALATION_SECONDS": "900",
            "REFUNDS_SLOW_RETRY_SECONDS": "300",
            "REFUNDS_DEMO_PROVIDER_URL": "http://fault-proxy:8010",
        }

    def compose(self, *args: str, capture: bool = False, check: bool = True) -> str:
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                self.project,
                "-f",
                "compose.yaml",
                "-f",
                "compose.demo.yaml",
                *args,
            ],
            cwd=ROOT,
            env=self.env,
            check=check,
            timeout=240,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE if capture else None,
        )
        return (result.stdout or "").strip()

    def ledger(self) -> list:
        raw = self.compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-XAt",
            "-U",
            "refunds",
            "-d",
            "payment_simulator",
            "-c",
            "SELECT COALESCE(json_agg(json_build_array(refund_id, amount_kopecks, currency)), "
            "'[]'::json) FROM provider_disbursements",
            capture=True,
        )
        return json.loads(raw)

    def run(self) -> None:
        self.compose("up", "-d", "--build", "--wait", "--wait-timeout", "60")
        base = "http://" + self.compose("port", "api", "8000", capture=True)
        path = f"/api/v1/orders/{ORDER_ID}/refunds"
        worker_before = self.compose("ps", "-aq", "worker", capture=True)
        require(bool(worker_before), "Initial worker container was missing")

        def request(target: str, key: str | None = None) -> tuple[int, dict]:
            headers = {"Authorization": "Bearer local-demo-token"}
            body = None
            if key is not None:
                body = BODY
                headers |= {"Idempotency-Key": key, "Content-Type": "application/json"}
            try:
                with urlopen(
                    Request(base + target, headers=headers, data=body), timeout=10
                ) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                with error:
                    return error.code, json.load(error)

        start = Barrier(2, timeout=5)

        def submit(key: str) -> tuple[int, dict, str]:
            start.wait()
            return (*request(path, key), key)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit, str(uuid4())) for _ in range(2)]
            first, second = sorted(
                (future.result(timeout=15) for future in futures), key=lambda response: response[0]
            )
        require(
            (first[0], second[0]) == (202, 409), f"Unexpected responses: {first[:2]}, {second[:2]}"
        )
        require(
            second[1]["code"] == "INSUFFICIENT_REFUNDABLE_AMOUNT"
            and second[1]["details"]["available_kopecks"] == 30_000,
            f"Unexpected rejection: {second[1]}",
        )
        refund_id = first[1]["refund_id"]
        location = f"/api/v1/refunds/{refund_id}"
        print(
            f"202 accepted, 409 rejected, available=30000 kopecks, refund_id={refund_id}",
            flush=True,
        )

        def response_was_lost() -> bool:
            proxy_log = self.compose("logs", "--no-color", "fault-proxy", capture=True)
            worker_log = self.compose("logs", "--no-color", "worker", capture=True)
            return f"provider_reply_dropped {refund_id}" in proxy_log and any(
                refund_id in line and "PROVIDER_CONNECTION_ERROR" in line
                for line in worker_log.splitlines()
            )

        wait_until(
            response_was_lost, "the provider reply to be dropped and the worker to observe it"
        )
        require(
            self.ledger() == [[refund_id, 70_000, "RUB"]], "Expected one payout before recovery"
        )
        require(
            request(location)[1]["status"] == "PENDING", "Refund finished before the worker restart"
        )
        print(
            "Provider committed one payout, reply was lost, API still reports PENDING.", flush=True
        )

        self.compose("kill", "-s", "SIGKILL", "worker")
        self.env["REFUNDS_DEMO_PROVIDER_URL"] = "http://simulator:8001"
        self.compose("up", "-d", "--no-deps", "--force-recreate", "worker")
        worker_after = self.compose("ps", "-aq", "worker", capture=True)
        require(
            bool(worker_after) and worker_after != worker_before,
            "Worker container was not replaced",
        )
        wait_until(lambda: request(location)[1]["status"] == "SUCCEEDED", "SUCCEEDED after restart")
        simulator_log = self.compose("logs", "--no-color", "simulator", capture=True)
        require(
            simulator_log.count(f"PUT /internal/v1/refunds/{refund_id} ") == 1
            and f"GET /internal/v1/refunds/{refund_id} " in simulator_log,
            "Expected one provider PUT followed by reconciliation via GET",
        )
        require(self.ledger() == [[refund_id, 70_000, "RUB"]], "Unexpected payout after recovery")
        replay_status, replay = request(path, first[2])
        require(
            replay_status == 200 and replay["refund_id"] == refund_id, "Replay changed the refund"
        )
        require(request(path, second[2]) == second[:2], "Replay changed the rejection")
        require(
            request(path, str(uuid4())) == second[:2], "Recovered payment has the wrong balance"
        )
        print(
            "SUCCEEDED after restart, one payout=70000 kopecks, available=30000 kopecks.",
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the isolated refund recovery demo.")
    parser.add_argument("--logs", type=Path, help="Save Compose service logs before cleanup.")
    args = parser.parse_args()
    demo = Demo()
    failed = True
    try:
        demo.run()
        failed = False
    finally:
        try:
            if failed or args.logs:
                logs = demo.compose(
                    "logs", "--no-color", "--tail", "150", capture=True, check=False
                )
                if failed:
                    print(logs, flush=True)
                if args.logs:
                    args.logs.parent.mkdir(parents=True, exist_ok=True)
                    args.logs.write_text(logs + "\n", encoding="utf-8")
        finally:
            demo.compose(
                "down", "--volumes", "--remove-orphans", "--rmi", "local", check=not failed
            )


if __name__ == "__main__":
    main()
