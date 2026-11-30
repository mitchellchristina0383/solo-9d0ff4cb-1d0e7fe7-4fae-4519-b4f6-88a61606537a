#!/usr/bin/env python3
"""End-to-end drill against a running server: python scripts/smoke_drill.py URL

Exercises the three scenarios called out in the delivery checklist:

1. extension API goes offline mid-teardown,
2. a delayed Job list returns an empty list after the API went offline,
3. volume cleanup is reported while that list request is still in flight.

It also checks that new resources are refused during teardown and that the
namespace is only deleted after a trusted relist once the API is back.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080").rstrip("/")

failures: list[str] = []


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.status, json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def check(label: str, condition: bool, detail: str = "") -> None:
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {label}" + (f" — {detail}" if detail else ""))
    if not condition:
        failures.append(label)


def blocking_codes(state: dict) -> set[str]:
    return {reason["code"] for reason in state["blocking_reasons"]}


def run() -> None:
    print(f"# 目标: {BASE}")

    code, state = call("POST", "/api/reset")
    check("重置演练", code == 200 and state["namespace"]["phase"] == "Active")
    check(
        "初始资源：1 个 ConfigMap + 2 个作业",
        state["counts"]["configmaps"] == 1 and state["counts"]["jobs"] == 2,
        f"configmaps={state['counts']['configmaps']} jobs={state['counts']['jobs']}",
    )

    # ---- 场景 1：清退期间拒绝新建 -------------------------------------
    code, state = call("POST", "/api/teardown")
    check("开始清退", code == 200 and state["namespace"]["phase"] == "Terminating")
    check("ConfigMap 已被清理", state["counts"]["configmaps"] == 0)
    jobs = {job["name"]: job for job in state["jobs"]}
    check(
        "带终结器的作业等待卷清理",
        jobs["load-test-batch"]["status"] == "terminating_awaiting_volume"
        and "test.example.com/volume-cleanup" in jobs["load-test-batch"]["finalizers"],
        jobs["load-test-batch"]["status_label"],
    )

    code, body = call("POST", "/api/resources", {"kind": "ConfigMap", "name": "late-config"})
    check("清退期间拒绝新建 ConfigMap", code == 403 and body.get("reason") == "NamespaceTerminating")
    code, body = call("POST", "/api/resources", {"kind": "Job", "name": "late-job"})
    check("清退期间拒绝新建作业", code == 403)

    # ---- 场景 2：接口失联（延迟列举进行中） ----------------------------
    inflight: dict = {}
    done = threading.Event()

    def slow_list() -> None:
        inflight["result"] = call("POST", "/api/jobs/list", {"delay_ms": 3000})
        done.set()

    started = time.monotonic()
    thread = threading.Thread(target=slow_list)
    thread.start()
    time.sleep(0.4)

    t0 = time.monotonic()
    code, state = call("POST", "/api/extension", {"online": False})
    toggle_ms = (time.monotonic() - t0) * 1000
    check(
        "列举进行中仍能切换接口离线（不被阻塞）",
        code == 200 and toggle_ms < 1500,
        f"耗时 {toggle_ms:.0f} ms",
    )
    check(
        "离线后 ConfigMap 仍保持已清理",
        state["counts"]["configmaps"] == 0,
    )
    check(
        "离线后作业列为待核",
        all(job["status"] == "pending_verification" for job in state["jobs"]),
        "、".join(job["status_label"] for job in state["jobs"]),
    )

    t0 = time.monotonic()
    code, state = call("POST", "/api/jobs/load-test-batch/volume-cleanup")
    cleanup_ms = (time.monotonic() - t0) * 1000
    check(
        "列举进行中仍能报告卷清理完成",
        code == 200
        and state["jobs"][0]["volume_cleanup_reported"] is True
        and state["jobs"][0]["status"] == "pending_verification",
        f"耗时 {cleanup_ms:.0f} ms",
    )

    thread.join(timeout=15)
    check("延迟列举请求已完成", done.is_set(), f"总耗时 {time.monotonic() - started:.1f}s")
    list_code, list_body = inflight.get("result", (0, {}))
    observation = list_body.get("observation", {})
    check(
        "失联期间完成的列举回包被判定为不可信",
        list_code == 200
        and observation.get("trusted") is False
        and observation.get("online_at_completion") is False,
        "；".join(observation.get("stale_reasons", [])),
    )

    code, state = call("GET", "/api/state")
    check(
        "失联期间的列举未结束清退，作业仍待核",
        state["namespace"]["phase"] == "Terminating"
        and state["counts"]["jobs"] == 1
        and state["jobs"][0]["status"] == "pending_verification"
        and state["jobs_confirmation"]["confirmed"] is False,
        f"phase={state['namespace']['phase']} blockers={sorted(blocking_codes(state))}",
    )
    check(
        "页面状态中“剩余资源”与阻塞原因可见",
        state["counts"]["configmaps"] == 0
        and bool(state["blocking_reasons"]),
        "；".join(reason["text"] for reason in state["blocking_reasons"]),
    )

    # ---- 场景 3：接口恢复后重新列举 ------------------------------------
    code, state = call("POST", "/api/extension", {"online": True})
    check("扩展接口恢复在线", code == 200 and state["extension"]["online"] is True)
    check(
        "恢复后作业（已报告卷清理）被接口回收",
        state["counts"]["jobs"] == 0,
    )
    check(
        "尚未重新列举时仍不能删除命名空间",
        state["namespace"]["phase"] == "Terminating"
        and "jobs_unverified" in blocking_codes(state),
        "；".join(reason["text"] for reason in state["blocking_reasons"]),
    )

    # ---- 场景 4：离线前发起、恢复后才返回的空列表 ----------------------
    # Start an empty-result list while online, flap the interface offline and
    # back before the response arrives.  The response is empty and completes
    # online, but it was started before the flap: it must not be trusted.
    empty_late: dict = {}
    empty_done = threading.Event()

    def late_empty_list() -> None:
        empty_late["result"] = call("POST", "/api/jobs/list", {"delay_ms": 3000})
        empty_done.set()

    started = time.monotonic()
    thread = threading.Thread(target=late_empty_list)
    thread.start()
    time.sleep(0.5)
    call("POST", "/api/extension", {"online": False})
    time.sleep(0.3)
    call("POST", "/api/extension", {"online": True})
    thread.join(timeout=15)
    check("空列表延迟请求已完成", empty_done.is_set(), f"总耗时 {time.monotonic() - started:.1f}s")
    empty_code, empty_body = empty_late.get("result", (0, {}))
    empty_obs = empty_body.get("observation", {})
    check(
        "离线前发起、恢复后返回的空列表不可信",
        empty_code == 200
        and empty_body.get("items") == []
        and empty_obs.get("trusted") is False
        and empty_obs.get("online_at_completion") is True,
        "；".join(empty_obs.get("stale_reasons", [])),
    )
    code, state = call("GET", "/api/state")
    check(
        "空列表回包未结束清退",
        state["namespace"]["phase"] == "Terminating"
        and state["jobs_confirmation"]["confirmed"] is False
        and "jobs_unverified" in blocking_codes(state),
        f"phase={state['namespace']['phase']}；"
        + "；".join(reason["text"] for reason in state["blocking_reasons"]),
    )
    check(
        "页面记录最近一次列举为不可信",
        state["last_observation"]["trusted"] is False,
        "；".join(state["last_observation"]["stale_reasons"]),
    )

    code, body = call("POST", "/api/jobs/list", {"delay_ms": 1200})
    check("恢复后重新列举成功", code == 200 and body["observation"]["trusted"] is True)

    code, state = call("GET", "/api/state")
    check(
        "两类资源确认清空后命名空间被删除",
        state["namespace"]["phase"] == "Deleted" and not state["blocking_reasons"],
        f"phase={state['namespace']['phase']}",
    )
    check(
        "页面剩余资源归零",
        state["counts"]["configmaps"] == 0
        and state["counts"]["jobs"] == 0,
        f"剩余 {state['counts']['configmaps'] + state['counts']['jobs']} 个",
    )

    code, body = call("POST", "/api/resources", {"kind": "Job", "name": "after-delete"})
    check("已删除的命名空间拒绝新建资源", code == 403)

    print()
    if failures:
        print(f"共 {len(failures)} 项未通过：")
        for item in failures:
            print(f"  - {item}")
        sys.exit(1)
    print("全部检查通过。")


if __name__ == "__main__":
    run()
