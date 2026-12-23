"""Checks a running deployment from the outside. Read-only unless --image is given.

    python scripts/smoke_test.py https://api.example.com
    python scripts/smoke_test.py https://api.example.com --image backend/data/sample_sar/demo_oil_scene_03.tif

With --image it also uploads that file, waits for the result, reloads it and downloads its reports. That creates one
investigation, which stays in the database, so use a dedicated test image. For a deployment with sign-in, put an
access token in SMOKE_TOKEN; without one, the script checks that investigations are refused.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base_url")
    ap.add_argument("--image")
    ap.add_argument("--expect-verdict", help="for example Oil")
    ap.add_argument("--timeout", type=float, default=300, help="seconds to wait for the analysis")
    args = ap.parse_args()
    token, failures = os.environ.get("SMOKE_TOKEN"), []

    def call(path, method="GET", body=None, headers=None):
        time.sleep(0.5)  # hosting providers block bursts
        headers = {"User-Agent": "deployment-smoke-test", **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
        request = urllib.request.Request(args.base_url.rstrip("/") + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=90) as r:  # a sleeping free server needs up to a minute
                status, raw, kind = r.status, r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            status, raw, kind = e.code, e.read(), e.headers.get("Content-Type", "")
        return status, json.loads(raw) if "json" in kind and raw else raw

    def check(name, ok, seen=""):
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  ({str(seen)[:200]})"), flush=True)
        if not ok:
            failures.append(name)
        return ok

    status, body = call("/health")
    check("server is up", status == 200 and body.get("status") == "ok", (status, body))
    status, body = call("/ready")
    check("server and database are ready", status == 200 and body.get("status") == "ready"
          and body["checks"]["database"] == "ok", (status, body))
    check("model is loaded", isinstance(body, dict) and body.get("ml_available") is True, body)
    status, body = call("/api/investigations?limit=1")
    if status == 401 and not token:
        check("investigations need a sign-in", True)
    else:
        check("investigation list loads", status == 200, (status, body))
    status, body = call("/api/spill/does-not-exist")
    check("unknown investigation is refused", status in (401, 404), (status, body))

    if args.image:
        name = os.path.basename(args.image)
        with open(args.image, "rb") as f:
            image = f.read()

        def upload(data, key):
            head = f'--smoke\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n\r\n'.encode()
            return call("/api/satellite/upload?detector=auto&async_job=true&channel_order=VH,VV", "POST",
                        head + data + b"\r\n--smoke--\r\n",
                        {"Content-Type": "multipart/form-data; boundary=smoke", "Idempotency-Key": key})

        status, body = upload(b"not an image", str(uuid.uuid4()))
        check("damaged image is refused with a reason", status in (400, 415, 422) and bool(body.get("detail")), (status, body))
        key = str(uuid.uuid4())
        status, job = upload(image, key)
        if check("image is accepted", status in (200, 202), (status, job)):
            status, again = upload(image, key)
            check("sending it twice does not start a second analysis",
                  status in (200, 202) and again.get("id") == job.get("id"), (status, again))
            deadline = time.monotonic() + args.timeout
            state = job
            while state.get("status") in ("queued", "running", "committing") and time.monotonic() < deadline:
                time.sleep(3)
                state = call(f"/api/jobs/{job['id']}")[1]
            if check("analysis finishes", str(state.get("status")).startswith("completed"), state):
                inv = state["result_investigation_id"]
                status, saved = call(f"/api/spill/{inv}")
                check("result reloads", status == 200 and saved.get("id") == inv, status)
                verdict = saved.get("satellite", {}).get("canonical_verdict")
                print(f"      verdict: {verdict}, detector: {saved.get('satellite', {}).get('detector_used')}")
                if args.expect_verdict:
                    check("verdict is as expected", verdict == args.expect_verdict, verdict)
                for path in (f"/api/report/{inv}", f"/api/report/{inv}?fmt=pdf", f"/api/report/{inv}?fmt=csv"):
                    status, report = call(path)
                    check(f"report downloads ({path.partition('fmt=')[2] or 'markdown'})", status == 200 and bool(report), status)

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
