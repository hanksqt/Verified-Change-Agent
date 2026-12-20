"""`python -m vca.sim.ping HOST [ping options] IP`: a ping in the simulator, printed the way
iputils ping prints it, so Prober and the probe server read it unchanged. Each echo request asks
the fabric model through the simulator's control endpoint (VCA_SIM)."""

import argparse
import sys
import time

import httpx

from vca.sim import target

DEFAULT_INTERVAL = 0.2  # real ping waits 1 s; the model answers at once


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vca.sim.ping")
    parser.add_argument("host")
    parser.add_argument("-c", type=int)
    parser.add_argument("-i", type=float, default=DEFAULT_INTERVAL)
    parser.add_argument("-w", type=float)
    parser.add_argument("-W", type=float)
    parser.add_argument("-O", action="store_true")
    parser.add_argument("-M")
    parser.add_argument("-s", type=int)
    parser.add_argument("ip")
    args = parser.parse_args(argv)
    sim = target.load()
    if sim is None:
        print("vca.sim.ping: VCA_SIM is not set", file=sys.stderr)
        return 2
    started, sent, received = time.monotonic(), 0, 0
    with httpx.Client(base_url=sim.control, timeout=5) as client:
        while True:
            sent += 1
            reply = client.post("/ping", json={"host": args.host, "ip": args.ip})
            if reply.status_code == 200 and reply.json().get("ok"):
                received += 1
                print(f"64 bytes from {args.ip}: icmp_seq={sent} ttl=64 time=0.1 ms", flush=True)
            elif args.O:
                print(f"no answer yet for icmp_seq={sent}", flush=True)
            if args.c is not None and sent >= args.c:
                break
            if args.w is not None and time.monotonic() - started + args.i > args.w:
                break
            time.sleep(args.i)
    loss = round(100 * (sent - received) / sent)
    print(f"\n--- {args.ip} ping statistics ---")
    print(f"{sent} packets transmitted, {received} received, {loss}% packet loss")
    return 0 if received else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
