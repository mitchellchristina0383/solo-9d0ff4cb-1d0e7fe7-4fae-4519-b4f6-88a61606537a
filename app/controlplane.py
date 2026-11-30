"""Simulated control plane for the pre-production namespace teardown drill.

The simulation keeps a single in-memory namespace with two kinds of resources:

* ConfigMaps belong to the "core" API.  They are always reachable and are
  removed as soon as teardown starts.
* Custom test Jobs are served by a simulated aggregated ("extension") API.
  That API can be taken offline from the drill page.  While it is offline the
  Jobs cannot be deleted or listed, so they stay in a "pending verification"
  (待核) state and block namespace deletion.

Namespace deletion only happens after both resource classes have been
confirmed empty.  ConfigMap emptiness is authoritative (deletes are processed
locally); Job emptiness requires a *trusted* list response: a list that started
and finished while the extension API was online and during which the control
plane generation did not change.  This is what makes a delayed, in-flight
empty list untrusted when the interface flips offline (or any other state
changes) while the request is pending.

The trusted empty list that justifies the deletion is frozen as immutable
teardown evidence (request id, start/completion timestamps, generation window).
Once the namespace is Deleted, taking the extension API offline or receiving
late list responses can neither invalidate the confirmation nor replace that
evidence; only a drill reset clears it.  Late responses are still recorded as
the latest observation so the page reports their verdict truthfully.

All state is guarded by an RLock.  Simulated network delay happens outside the
lock so the drill page can keep toggling the interface and reporting volume
cleanup while a list request is still pending.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections import deque
from copy import deepcopy
from datetime import datetime, timezone

VOLUME_FINALIZER = "test.example.com/volume-cleanup"
MAX_LIST_DELAY_MS = 15_000
MAX_EVENTS = 500
DEFAULT_NAMESPACE = "drill-preview"
_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")

DEFAULT_CONFIGMAPS = [
    {
        "name": "app-config",
        "data": {
            "LOG_LEVEL": "info",
            "FEATURE_PREVIEW": "on",
            "DRAIN_MODE": "graceful",
        },
    },
]

DEFAULT_JOBS = [
    {
        "name": "load-test-batch",
        "image": "registry.local/test/loadgen:1.4.2",
        "finalizers": [VOLUME_FINALIZER],
    },
    {
        "name": "smoke-check",
        "image": "registry.local/test/smoke:2.0.1",
        "finalizers": [],
    },
]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Rejection(Exception):
    """A control-plane operation refused by a simulated API."""

    def __init__(self, status: int, reason: str, message: str, *, extra=None):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message
        self.extra = extra or {}

    def to_dict(self) -> dict:
        body = {
            "kind": "Status",
            "apiVersion": "v1",
            "status": "Failure",
            "reason": self.reason,
            "message": self.message,
            "code": self.status,
        }
        body.update(self.extra)
        return body


class DrillControlPlane:
    """Thread-safe, in-memory model of the namespace teardown."""

    def __init__(self, namespace: str = DEFAULT_NAMESPACE):
        self._lock = threading.RLock()
        self.namespace_name = namespace
        self._event_seq = 0
        self._active_lists: set[str] = set()
        self._reset_locked("system")

    # ------------------------------------------------------------------
    # lifecycle / reset
    # ------------------------------------------------------------------
    def _reset_locked(self, actor: str) -> None:
        now = _utcnow()
        self.drill_id = uuid.uuid4().hex[:12]
        self.generation = 0
        self.extension_online = True
        self.namespace = {
            "name": self.namespace_name,
            "phase": "Active",
            "created_at": _iso(now),
            "teardown_started_at": None,
            "deleted_at": None,
        }
        self.configmaps = {
            spec["name"]: {
                "name": spec["name"],
                "data": deepcopy(spec["data"]),
                "created_at": _iso(now),
            }
            for spec in DEFAULT_CONFIGMAPS
        }
        self.jobs = {
            spec["name"]: {
                "name": spec["name"],
                "image": spec["image"],
                "finalizers": list(spec["finalizers"]),
                "created_at": _iso(now),
                "deletion_requested_at": None,
                "volume_cleanup_reported": False,
                "volume_cleanup_reported_at": None,
            }
            for spec in DEFAULT_JOBS
        }
        self.jobs_confirmation = None
        self.last_observation = None
        self.events = deque(maxlen=MAX_EVENTS)
        self._event_locked(
            actor,
            "drill.reset",
            f"演练已重置：命名空间 {self.namespace_name} 含 "
            f"{len(self.configmaps)} 个 ConfigMap、{len(self.jobs)} 个测试作业",
        )

    def reset(self) -> dict:
        with self._lock:
            self._reset_locked("operator")
            return self.state_locked()

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _event_locked(
        self, actor: str, action: str, message: str, level: str = "info"
    ) -> dict:
        self._event_seq += 1
        event = {
            "seq": self._event_seq,
            "ts": _iso(_utcnow()),
            "actor": actor,
            "action": action,
            "message": message,
            "level": level,
        }
        self.events.append(event)
        return event

    def _touch_locked(self) -> None:
        """Mark the control plane state as changed.

        Every mutation bumps the generation.  A Job list only counts as
        evidence of an empty namespace if its start and end generation match.
        """
        self.generation += 1

    def _delete_configmaps_locked(self, actor: str) -> None:
        for name in sorted(list(self.configmaps)):
            del self.configmaps[name]
            self._touch_locked()
            self._event_locked(
                actor, "configmap.deleted", f"ConfigMap {name} 已删除（内置 API，不依赖扩展接口）"
            )

    def _reconcile_jobs_locked(self, actor: str) -> None:
        """Drive the simulated Job deletion workflow while the API is online."""
        if self.namespace["phase"] != "Terminating" or not self.extension_online:
            return
        for name in sorted(list(self.jobs)):
            job = self.jobs.get(name)
            if job is None:
                continue
            if job["deletion_requested_at"] is None:
                job["deletion_requested_at"] = _iso(_utcnow())
                self._touch_locked()
                self._event_locked(
                    actor,
                    "job.delete.accepted",
                    f"扩展接口已受理作业 {name} 的删除请求",
                )
            if job["volume_cleanup_reported"] and VOLUME_FINALIZER in job["finalizers"]:
                job["finalizers"].remove(VOLUME_FINALIZER)
                self._touch_locked()
                self._event_locked(
                    actor,
                    "job.finalizer.removed",
                    f"作业 {name} 的卷清理终结器已移除",
                )
            if job["deletion_requested_at"] and not job["finalizers"]:
                del self.jobs[name]
                self._touch_locked()
                self._event_locked(
                    actor, "job.deleted", f"作业 {name} 已从命名空间删除"
                )

    def _jobs_confirmed_locked(self) -> bool:
        confirmation = self.jobs_confirmation
        if not confirmation or confirmation["drill_id"] != self.drill_id:
            return False
        # Once the namespace has been deleted the trusted empty list is frozen
        # evidence for the rest of the drill: taking the extension API offline
        # (which bumps the generation) or receiving late list responses can
        # neither re-open nor replace the confirmation.  It is only cleared by
        # a reset, which rotates the drill_id.
        if self.namespace["phase"] == "Deleted":
            return True
        return bool(
            confirmation["generation"] == self.generation
            and self.extension_online
            and not self.jobs
        )

    def _evaluate_locked(self) -> None:
        if self.namespace["phase"] != "Terminating":
            return
        if self.configmaps or self.jobs:
            return
        if not self._jobs_confirmed_locked():
            return
        self.namespace["phase"] = "Deleted"
        self.namespace["deleted_at"] = _iso(_utcnow())
        self._event_locked(
            "controller",
            "namespace.deleted",
            f"两类资源均已确认清空，命名空间 {self.namespace_name} 已删除，清退完成",
            level="success",
        )

    # ------------------------------------------------------------------
    # read model
    # ------------------------------------------------------------------
    def _job_view_locked(self, job: dict) -> dict:
        teardown = self.namespace["phase"] == "Terminating"
        accepted = job["deletion_requested_at"] is not None
        cleanup_required = VOLUME_FINALIZER in job["finalizers"]
        if teardown and not self.extension_online:
            # The aggregated API is unreachable: nothing about a remaining Job
            # can be trusted, including a delete that was accepted earlier.
            status = "pending_verification"
            label = "待核：扩展接口失联，作业状态无法确认"
        elif not teardown and not accepted:
            status, label = "running", "运行中"
        elif accepted and job["finalizers"]:
            if job["volume_cleanup_reported"]:
                status = "awaiting_api_finalizer_release"
                label = "卷清理已报告，等待接口移除终结器"
            else:
                status = "terminating_awaiting_volume"
                label = "删除已受理，等待模拟卷清理完成"
        elif accepted:
            status, label = "terminating", "删除中"
        else:
            status, label = "pending_verification", "待核：删除请求尚未被扩展接口受理"
        return {
            "name": job["name"],
            "image": job["image"],
            "finalizers": list(job["finalizers"]),
            "created_at": job["created_at"],
            "deletion_requested_at": job["deletion_requested_at"],
            "volume_cleanup_required": cleanup_required,
            "volume_cleanup_reported": job["volume_cleanup_reported"],
            "volume_cleanup_reported_at": job["volume_cleanup_reported_at"],
            "status": status,
            "status_label": label,
        }

    def _confirmation_view_locked(self) -> dict:
        confirmation = self.jobs_confirmation
        confirmed = self._jobs_confirmed_locked()
        phase = self.namespace["phase"]
        frozen = bool(
            confirmation
            and confirmation["drill_id"] == self.drill_id
            and phase == "Deleted"
        )
        freshness = "none"
        if confirmation:
            if confirmation["drill_id"] != self.drill_id:
                freshness = "drill_changed"
            elif frozen:
                # The drill is complete: the recorded list stays the immutable
                # basis for the deletion even if the interface flaps afterwards.
                freshness = "frozen"
            elif confirmation["generation"] != self.generation:
                freshness = "stale"
            elif not self.extension_online:
                freshness = "api_offline"
            else:
                freshness = "valid"
        evidence = confirmation.get("evidence") if confirmation else None
        return {
            "confirmed": confirmed,
            "frozen": frozen,
            "freshness": freshness,
            "confirmed_at": confirmation["confirmed_at"] if confirmation else None,
            "generation": confirmation["generation"] if confirmation else None,
            "current_generation": self.generation,
            "observation_id": confirmation["observation_id"] if confirmation else None,
            # Full snapshot of the trusted empty list that justified the
            # deletion; kept until reset so it survives page refreshes and any
            # later (possibly untrusted) list responses.
            "evidence": deepcopy(evidence) if evidence else None,
        }

    def _blocking_reasons_locked(self) -> list[dict]:
        phase = self.namespace["phase"]
        if phase == "Active":
            return [
                {
                    "code": "not_started",
                    "text": "命名空间尚未进入清退流程，资源仍在运行",
                    "level": "info",
                }
            ]
        if phase == "Deleted":
            return []

        reasons: list[dict] = []
        if self.configmaps:
            reasons.append(
                {
                    "code": "configmaps_remaining",
                    "text": f"仍有 {len(self.configmaps)} 个 ConfigMap 未清理："
                    + "、".join(sorted(self.configmaps)),
                    "level": "warn",
                }
            )
        awaiting_volume = [
            job
            for job in self.jobs.values()
            if VOLUME_FINALIZER in job["finalizers"]
            and not job["volume_cleanup_reported"]
        ]
        if not self.extension_online:
            reasons.append(
                {
                    "code": "extension_offline",
                    "text": "扩展接口失联：自定义作业 API 不可达，作业清单无法核验",
                    "level": "error",
                }
            )
            pending = list(self.jobs.values())
            if pending:
                reasons.append(
                    {
                        "code": "jobs_pending_verification",
                        "text": f"{len(pending)} 个作业待核（"
                        + "、".join(sorted(job["name"] for job in pending))
                        + "），删除结果无法确认；需等扩展接口恢复后重新列举",
                        "level": "error",
                    }
                )
        elif self.jobs:
            reasons.append(
                {
                    "code": "jobs_remaining",
                    "text": f"仍有 {len(self.jobs)} 个作业未删除："
                    + "、".join(sorted(self.jobs)),
                    "level": "warn",
                }
            )
        if awaiting_volume and self.extension_online:
            names = sorted(job["name"] for job in awaiting_volume)
            reasons.append(
                {
                    "code": "volume_cleanup_pending",
                    "text": f"{len(names)} 个作业等待模拟卷清理完成"
                    f"（终结器 {VOLUME_FINALIZER}）：" + "、".join(names),
                    "level": "warn",
                }
            )
        if self.extension_online and not self.jobs:
            confirmation = self.jobs_confirmation
            if not self._jobs_confirmed_locked():
                if confirmation and confirmation["generation"] != self.generation:
                    detail = "上一次作业列举已因接口状态或资源变化失效"
                elif self.last_observation and not self.last_observation["trusted"]:
                    detail = "最近一次作业列举回包不可信"
                else:
                    detail = "尚未在接口在线时列举确认"
                reasons.append(
                    {
                        "code": "jobs_unverified",
                        "text": f"作业已清空，但{detail}；请重新列举作业后再结束清退",
                        "level": "error",
                    }
                )
        return reasons

    def state_locked(self) -> dict:
        phase = self.namespace["phase"]
        jobs = [self._job_view_locked(job) for job in self.jobs.values()]
        jobs.sort(key=lambda item: item["name"])
        reasons = self._blocking_reasons_locked()
        return {
            "drill_id": self.drill_id,
            "server_time": _iso(_utcnow()),
            "namespace": deepcopy(self.namespace),
            "extension": {
                "online": self.extension_online,
                "generation": self.generation,
            },
            "teardown_active": phase == "Terminating",
            "counts": {
                "configmaps": len(self.configmaps),
                "jobs": len(jobs),
                "jobs_awaiting_volume": sum(
                    1
                    for job in jobs
                    if job["volume_cleanup_required"]
                    and not job["volume_cleanup_reported"]
                ),
                "jobs_pending_verification": sum(
                    1 for job in jobs if job["status"] == "pending_verification"
                ),
            },
            "configmaps": [
                {
                    "name": cm["name"],
                    "created_at": cm["created_at"],
                    "keys": sorted(cm["data"]),
                }
                for cm in sorted(self.configmaps.values(), key=lambda item: item["name"])
            ],
            "jobs": jobs,
            "jobs_confirmation": self._confirmation_view_locked(),
            "last_observation": deepcopy(self.last_observation),
            "blocking_reasons": reasons,
            "ready_to_delete": self._ready_to_delete_locked(),
            "events": list(self.events)[-30:],
        }

    def _ready_to_delete_locked(self) -> bool:
        return bool(
            self.namespace["phase"] == "Terminating"
            and not self.configmaps
            and not self.jobs
            and self.extension_online
            and self._jobs_confirmed_locked()
        )

    def state(self) -> dict:
        with self._lock:
            return self.state_locked()

    def events(self) -> list[dict]:
        with self._lock:
            return list(self.events)

    # ------------------------------------------------------------------
    # commands
    # ------------------------------------------------------------------
    def start_teardown(self, actor: str = "operator") -> dict:
        with self._lock:
            if self.namespace["phase"] == "Deleted":
                raise Rejection(409, "AlreadyDeleted", "命名空间已删除，无需重复清退")
            if self.namespace["phase"] == "Terminating":
                raise Rejection(409, "AlreadyTerminating", "命名空间已在清退中")
            self.namespace["phase"] = "Terminating"
            self.namespace["teardown_started_at"] = _iso(_utcnow())
            self._touch_locked()
            self._event_locked(
                actor,
                "teardown.started",
                f"开始清退命名空间 {self.namespace_name}；清退期间拒绝新建资源",
                level="warn",
            )
            self._delete_configmaps_locked(actor)
            self._reconcile_jobs_locked(actor)
            self._evaluate_locked()
            return self.state_locked()

    def set_extension_online(self, online: bool, actor: str = "operator") -> dict:
        with self._lock:
            if online == self.extension_online:
                return self.state_locked()
            self.extension_online = online
            self._touch_locked()
            self._event_locked(
                actor,
                "extension.online" if online else "extension.offline",
                "扩展接口已恢复在线" if online else "扩展接口已离线：作业进入待核",
                level="info" if online else "error",
            )
            if online:
                self._reconcile_jobs_locked(actor)
            self._evaluate_locked()
            return self.state_locked()

    def list_jobs(self, delay_ms: int = 0, actor: str = "page") -> dict:
        if not isinstance(delay_ms, int) or delay_ms < 0:
            raise Rejection(400, "BadRequest", "delay_ms 必须为非负整数")
        delay_ms = min(delay_ms, MAX_LIST_DELAY_MS)

        with self._lock:
            if not self.extension_online:
                self._event_locked(
                    actor,
                    "jobs.list.rejected",
                    "扩展接口离线，作业列举请求失败",
                    level="error",
                )
                raise Rejection(
                    503,
                    "ExtensionAPIUnavailable",
                    "扩展接口不可达，无法列举自定义作业",
                    extra={"api": "test.example.com/v1", "drill_id": self.drill_id},
                )
            drill_id = self.drill_id
            start_generation = self.generation
            started_at = _iso(_utcnow())
            observation_id = uuid.uuid4().hex[:10]
            online_at_start = True
            self._active_lists.add(observation_id)

        # Simulated slow network: never hold the lock while waiting, so other
        # drill-page actions (offline toggle, volume cleanup) stay responsive.
        try:
            if delay_ms:
                time.sleep(delay_ms / 1000.0)
        finally:
            with self._lock:
                self._active_lists.discard(observation_id)

        with self._lock:
            online_at_completion = self.extension_online
            end_generation = self.generation
            items = [self._job_view_locked(job) for job in self.jobs.values()]
            items.sort(key=lambda item: item["name"])
            stale_reasons: list[str] = []
            if drill_id != self.drill_id:
                stale_reasons.append("演练已被重置，回包属于上一轮演练")
            if not online_at_completion:
                stale_reasons.append("扩展接口在列举期间离线")
            if start_generation != end_generation:
                stale_reasons.append(
                    "列举期间控制面状态发生变化"
                    f"（generation {start_generation} → {end_generation}）"
                )
            trusted = not stale_reasons
            observation = {
                "id": observation_id,
                "drill_id": drill_id,
                "started_at": started_at,
                "completed_at": _iso(_utcnow()),
                "delay_ms": delay_ms,
                "start_generation": start_generation,
                "end_generation": end_generation,
                "online_at_start": online_at_start,
                "online_at_completion": online_at_completion,
                "item_count": len(items),
                "trusted": trusted,
                "stale_reasons": stale_reasons,
            }
            if drill_id != self.drill_id:
                # This response belongs to a drill that no longer exists; it
                # must not be recorded as the current drill's observation.
                self._event_locked(
                    actor,
                    "jobs.list.stale_drill",
                    "忽略上一轮演练的列举回包",
                    level="warn",
                )
                return {
                    "api": "test.example.com/v1",
                    "kind": "JobList",
                    "namespace": self.namespace_name,
                    "items": items,
                    "observation": observation,
                }
            if trusted and not items and self.namespace["phase"] == "Terminating":
                self.jobs_confirmation = {
                    "drill_id": self.drill_id,
                    "generation": self.generation,
                    "confirmed_at": observation["completed_at"],
                    "observation_id": observation_id,
                    # Keep the whole trusted empty list (request id, start/end
                    # timestamps, generation window) as the deletion evidence.
                    "evidence": deepcopy(observation),
                }
                self._event_locked(
                    actor,
                    "jobs.confirmed.empty",
                    "可信空列表：已登记作业清空确认",
                    level="success",
                )
            if self.namespace["phase"] == "Deleted":
                # Teardown is already complete.  The response is still recorded
                # as the latest observation (the page must show its verdict
                # truthfully), but it can neither create nor replace the frozen
                # confirmation that justified the deletion.
                self._event_locked(
                    actor,
                    "jobs.list.after_deleted",
                    "清退已完成：后续列举回包不改变已确认清空结论，清退依据继续保留",
                    level="info",
                )
            self.last_observation = observation
            self._event_locked(
                actor,
                "jobs.listed",
                f"列举作业完成：{len(items)} 项，延迟 {delay_ms}ms，"
                + ("回包可信" if trusted else "回包不可信（" + "；".join(stale_reasons) + "）"),
                level="info" if trusted else "warn",
            )
            self._evaluate_locked()
            return {
                "api": "test.example.com/v1",
                "kind": "JobList",
                "namespace": self.namespace_name,
                "items": items,
                "observation": observation,
            }

    def report_volume_cleanup(self, job_name: str, actor: str = "operator") -> dict:
        with self._lock:
            job = self.jobs.get(job_name)
            if job is None:
                raise Rejection(404, "NotFound", f"作业 {job_name} 不存在")
            if VOLUME_FINALIZER not in job["finalizers"]:
                raise Rejection(
                    409,
                    "NoVolumeFinalizer",
                    f"作业 {job_name} 没有模拟卷清理终结器，无需报告",
                )
            if job["volume_cleanup_reported"]:
                return self.state_locked()
            job["volume_cleanup_reported"] = True
            job["volume_cleanup_reported_at"] = _iso(_utcnow())
            self._touch_locked()
            self._event_locked(
                actor,
                "volume.cleanup.reported",
                f"已报告作业 {job_name} 的模拟卷清理完成"
                + ("" if self.extension_online else "；等待扩展接口恢复以移除终结器"),
                level="success" if self.extension_online else "warn",
            )
            self._reconcile_jobs_locked(actor)
            self._evaluate_locked()
            return self.state_locked()

    def attempt_namespace_delete(self, actor: str = "operator") -> dict:
        """Explicit "try to delete" step used by the drill page.

        The simulated controller also deletes the namespace automatically once
        every condition holds; this endpoint exists so the page can show the
        exact blocking reason when it does not.
        """
        with self._lock:
            phase = self.namespace["phase"]
            if phase == "Deleted":
                raise Rejection(409, "AlreadyDeleted", "命名空间已删除")
            if phase == "Active":
                raise Rejection(409, "NotTerminating", "命名空间尚未进入清退流程")
            if not self._ready_to_delete_locked():
                reasons = self._blocking_reasons_locked()
                self._event_locked(
                    actor,
                    "namespace.delete.blocked",
                    "尝试删除命名空间被拒绝：" + "；".join(item["text"] for item in reasons),
                    level="error",
                )
                raise Rejection(
                    409,
                    "NamespaceBlocked",
                    "两类资源尚未确认清空，命名空间删除被阻塞",
                    extra={"blocking_reasons": reasons},
                )
            self._evaluate_locked()
            return self.state_locked()

    def create_resource(
        self,
        kind: str,
        name: str,
        *,
        data: dict | None = None,
        image: str | None = None,
        finalizer: bool = False,
        actor: str = "operator",
    ) -> dict:
        kind = (kind or "").strip()
        if kind not in ("ConfigMap", "Job"):
            raise Rejection(400, "BadRequest", "kind 仅支持 ConfigMap 或 Job")
        name = (name or "").strip()
        if not name or len(name) > 63 or not _NAME_RE.match(name):
            raise Rejection(
                400,
                "InvalidName",
                "资源名必须为小写 DNS 标签（a-z0-9 和 -，最长 63 字符）",
            )
        with self._lock:
            if self.namespace["phase"] in ("Terminating", "Deleted"):
                self._event_locked(
                    actor,
                    "admission.rejected",
                    f"拒绝新建 {kind}/{name}：命名空间正在清退",
                    level="error",
                )
                raise Rejection(
                    403,
                    "NamespaceTerminating",
                    f"命名空间 {self.namespace_name} 正在清退，准入已拒绝新建 {kind}/{name}",
                )
            if kind == "ConfigMap":
                if name in self.configmaps:
                    raise Rejection(409, "AlreadyExists", f"ConfigMap {name} 已存在")
                self.configmaps[name] = {
                    "name": name,
                    "data": deepcopy(data or {"created_by": "drill"}),
                    "created_at": _iso(_utcnow()),
                }
            else:
                if name in self.jobs:
                    raise Rejection(409, "AlreadyExists", f"作业 {name} 已存在")
                self.jobs[name] = {
                    "name": name,
                    "image": image or "registry.local/test/custom:latest",
                    "finalizers": [VOLUME_FINALIZER] if finalizer else [],
                    "created_at": _iso(_utcnow()),
                    "deletion_requested_at": None,
                    "volume_cleanup_reported": False,
                    "volume_cleanup_reported_at": None,
                }
            self._touch_locked()
            self._event_locked(
                actor, "resource.created", f"已新建 {kind}/{name}"
            )
            return self.state_locked()
