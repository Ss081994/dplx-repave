#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
delphix_repave.py
Refined CLI for Delphix Repave APIs with auto session+login for every command.

Commands:
  prepare                  -> POST /repave/prepare
  apply                    -> POST /repave/apply
  status                   -> GET  /repave
  preview                  -> POST /repave/preview
  full-prepare             -> prepare + wait for PREPARE_SUCCESSFUL
  full-apply               -> preview + apply + wait for APPLY_SUCCESSFUL
  migrate                  -> prepare on SOURCE (wait) -> prompt -> preview/apply on TARGET (wait)

Examples:
  # Source engine: full prepare (waits until PREPARE_SUCCESSFUL)
  python delphix_repave.py --engine-url https://old ... full-prepare

  # Target engine: full apply (preview -> apply -> wait)
  python delphix_repave.py --engine-url https://new ... full-apply

  # One-shot migrate (source + target)
  python delphix_repave.py migrate \
    --source-engine-url https://old --target-engine-url https://new \
    --api-major 1 --api-minor 13 --api-micro 0 \
    --username sysadmin --password '***'
"""

import argparse
import json
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence

import requests


@dataclass
class Config:
    engine_url: str
    api_major: int
    api_minor: int
    api_micro: int
    username: str
    password: str
    verify_tls: bool = True
    timeout: int = 60


class DelphixError(RuntimeError):
    pass


class DelphixClient:
    def __init__(self, cfg: Config):
        base = cfg.engine_url.strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            base = "https://" + base
        self.base = base
        self.cfg = cfg
        self.sess = requests.Session()
        self.sess.headers.update({"Content-Type": "application/json"})
        self.sess.verify = cfg.verify_tls
        self._authed = False

    # -------- low-level http --------
    def _url(self, path: str) -> str:
        return f"{self.base}/{path.lstrip('/')}"

    def _check(self, r: requests.Response) -> Dict[str, Any]:
        try:
            payload = r.json()
        except Exception:
            raise DelphixError(f"Non-JSON response {r.status_code}: {r.text[:500]}")
        if r.ok:
            return payload
        raise DelphixError(f"HTTP {r.status_code}: {json.dumps(payload, indent=2)[:1000]}")

    def post(self, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
        r = self.sess.post(self._url(path), data=json.dumps(body), timeout=self.cfg.timeout)
        return self._check(r)

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        r = self.sess.get(self._url(path), params=params, timeout=self.cfg.timeout)
        return self._check(r)

    # -------- auth --------
    def establish_session(self) -> Dict[str, Any]:
        body = {
            "type": "APISession",
            "version": {
                "type": "APIVersion",
                "major": self.cfg.api_major,
                "minor": self.cfg.api_minor,
                "micro": self.cfg.api_micro,
            },
        }
        return self.post("resources/json/delphix/session", body)

    def login(self) -> Dict[str, Any]:
        body = {"type": "LoginRequest", "username": self.cfg.username, "password": self.cfg.password}
        return self.post("resources/json/delphix/login", body)

    def ensure_authenticated(self) -> None:
        if self._authed:
            return
        self.establish_session()
        self.login()
        self._authed = True

    # -------- repave APIs --------
    def repave_prepare(self, ignore_disable_sources_failures=False, enable_sources_on_failure=False) -> Dict[str, Any]:
        self.ensure_authenticated()
        body = {
            "type": "RepavePrepareParameters",
            "ignoreDisableSourcesFailures": bool(ignore_disable_sources_failures),
            "enableSourcesOnFailure": bool(enable_sources_on_failure),
        }
        return self.post("resources/json/delphix/repave/prepare", body)

    def repave_apply(self) -> Dict[str, Any]:
        self.ensure_authenticated()
        body = {"type": "BlockStorageRepaveApplyParameters"}
        return self.post("resources/json/delphix/repave/apply", body)

    def repave_status(self) -> Dict[str, Any]:
        self.ensure_authenticated()
        return self.get("resources/json/delphix/repave")

    def repave_preview(self) -> Dict[str, Any]:
        self.ensure_authenticated()
        body = {"type": "BlockStorageRepavePreviewParameters"}
        return self.post("resources/json/delphix/repave/preview", body)

    # -------- wait helpers --------
    def wait_for_state(self, desired: Sequence[str], poll_interval=15, timeout=3600, label="repave") -> Dict[str, Any]:
        want = set(desired)
        end = time.time() + timeout
        last = None
        while True:
            st = self.repave_status()
            state = st.get("state")
            detail = st.get("stateDetail")
            if state != last:
                print(f"[{label}] state={state} detail={detail}")
                last = state
            if state in want:
                print(f"[{label}] reached {state}")
                return st
            if time.time() >= end:
                raise TimeoutError(f"Timed out waiting for {sorted(want)} (last={state} detail={detail})")
            time.sleep(poll_interval)


# -------- CLI --------
def positive_int(v: str) -> int:
    i = int(v)
    if i <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return i


def base_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--engine-url", help="Engine URL/host (e.g. https://delphix.example.com)")
    p.add_argument("--api-major", type=int, required=True)
    p.add_argument("--api-minor", type=int, required=True)
    p.add_argument("--api-micro", type=int, required=True)
    p.add_argument("--username", required=True)
    p.add_argument("--password", required=True)
    p.add_argument("--insecure", action="store_true", help="Disable TLS verification")
    p.add_argument("--http-timeout", type=positive_int, default=60, help="Per-request timeout in seconds")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Delphix Repave helper (auto session+login).")
    sub = p.add_subparsers(dest="cmd", required=True)

    # Single-engine commands
    for cmd in ("prepare", "apply", "status", "preview", "full-prepare", "full-apply"):
        sp = sub.add_parser(cmd, help=f"{cmd} on a single engine")
        base_args(sp)
        if cmd in ("prepare", "full-prepare"):
            sp.add_argument("--ignore-disable-sources-failures", action="store_true", default=False)
            sp.add_argument("--enable-sources-on-failure", action="store_true", default=False)
        if cmd in ("full-prepare", "full-apply"):
            sp.add_argument("--poll-interval", type=positive_int, default=15)
            sp.add_argument("--timeout", type=positive_int, default=3600)

    # Migrate workflow: source + target
    mg = sub.add_parser("migrate", help="Prepare on source -> attach -> preview/apply on target (with polling).")
    mg.add_argument("--source-engine-url", required=True)
    mg.add_argument("--target-engine-url", required=True)
    mg.add_argument("--api-major", type=int, required=True)
    mg.add_argument("--api-minor", type=int, required=True)
    mg.add_argument("--api-micro", type=int, required=True)
    mg.add_argument("--username", required=True, help="Sysadmin username (used for both engines unless target overrides)")
    mg.add_argument("--password", required=True, help="Sysadmin password (used for both engines unless target overrides)")
    mg.add_argument("--target-username", help="Override target username")
    mg.add_argument("--target-password", help="Override target password")
    mg.add_argument("--insecure", action="store_true")
    mg.add_argument("--http-timeout", type=positive_int, default=60)
    mg.add_argument("--ignore-disable-sources-failures", action="store_true", default=False)
    mg.add_argument("--enable-sources-on-failure", action="store_true", default=False)
    mg.add_argument("--poll-interval", type=positive_int, default=15)
    mg.add_argument("--timeout", type=positive_int, default=3600)

    return p


def pp(prefix: str, payload: Dict[str, Any]) -> None:
    print(prefix)
    print(json.dumps(payload, indent=2, sort_keys=True))


def make_client(engine_url: str, args, username=None, password=None) -> DelphixClient:
    cfg = Config(
        engine_url=engine_url,
        api_major=args.api_major,
        api_minor=args.api_minor,
        api_micro=args.api_micro,
        username=username or args.username,
        password=password or args.password,
        verify_tls=not args.insecure,
        timeout=args.http-timeout if hasattr(args, "http-timeout") else args.http_timeout,  # handle hyphen quirk
    )
    return DelphixClient(cfg)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.cmd in ("prepare", "apply", "status", "preview", "full-prepare", "full-apply"):
            if not args.engine_url:
                raise SystemExit("--engine-url is required for this command")

            client = make_client(args.engine_url, args)

            if args.cmd == "prepare":
                resp = client.repave_prepare(
                    ignore_disable_sources_failures=args.ignore_disable_sources_failures,
                    enable_sources_on_failure=args.enable_sources_on_failure,
                )
                pp("Repave prepare submitted:", resp)
                print("Use 'status' or 'full-prepare' to monitor. Detach domain0 only after PREPARE_SUCCESSFUL.")

            elif args.cmd == "status":
                resp = client.repave_status()
                pp("Repave status:", resp)

            elif args.cmd == "preview":
                resp = client.repave_preview()
                pp("Repave preview:", resp)

            elif args.cmd == "apply":
                resp = client.repave_apply()
                pp("Repave apply submitted:", resp)

            elif args.cmd == "full-prepare":
                submit = client.repave_prepare(
                    ignore_disable_sources_failures=args.ignore_disable_sources_failures,
                    enable_sources_on_failure=args.enable_sources_on_failure,
                )
                pp("Repave prepare submitted:", submit)
                final = client.wait_for_state(["PREPARE_SUCCESSFUL"], args.poll_interval, args.timeout, label="prepare")
                pp("Final status:", final)
                print("Safe to detach domain0 storage devices now.")

            elif args.cmd == "full-apply":
                prev = client.repave_preview()
                pp("Repave preview:", prev)
                apply = client.repave_apply()
                pp("Repave apply submitted:", apply)
                final = client.wait_for_state(["APPLY_SUCCESSFUL"], args.poll_interval, args.timeout, label="apply")
                pp("Final status:", final)
                print("Apply completed successfully.")

        elif args.cmd == "migrate":
            # Source
            src_client = make_client(args.source_engine_url, args)
            submit = src_client.repave_prepare(
                ignore_disable_sources_failures=args.ignore_disable_sources_failures,
                enable_sources_on_failure=args.enable_sources_on_failure,
            )
            pp("[SOURCE] Repave prepare submitted:", submit)
            src_final = src_client.wait_for_state(["PREPARE_SUCCESSFUL"], args.poll_interval, args.timeout, label="source")
            pp("[SOURCE] Final status:", src_final)
            print("\n=== ACTION REQUIRED ===")
            print("Detach domain0 storage devices from SOURCE and attach to TARGET.")
            input("When finished, press Enter to continue with apply on TARGET...")

            # Target
            tgt_user = args.target_username or args.username
            tgt_pass = args.target_password or args.password
            tgt_client = make_client(args.target_engine_url, args, username=tgt_user, password=tgt_pass)

            preview = tgt_client.repave_preview()
            pp("[TARGET] Repave preview:", preview)
            apply = tgt_client.repave_apply()
            pp("[TARGET] Repave apply submitted:", apply)
            tgt_final = tgt_client.wait_for_state(["APPLY_SUCCESSFUL"], args.poll_interval, args.timeout, label="target")
            pp("[TARGET] Final status:", tgt_final)
            print("Migration completed successfully.")

        else:
            raise ValueError(f"Unknown command {args.cmd}")

    except (requests.RequestException, DelphixError, TimeoutError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
