"""密钥 OS 凭据库存储（权限模型 v2 · Phase 3 可选增强）。

背景：设置页保存的 API Key / MCP 密钥原先以明文 JSON 存在 ``app_meta`` 表
（``runtime_overrides`` / ``mcp_servers``），数据库备份/导出即可读到明文。
本模块提供可选的「OS 凭据库」存储：

- **Windows**：DPAPI（ctypes 调用 crypt32，零新依赖；用户+机器绑定，密文绑定密钥名）；
- **其他平台**：若环境已安装 ``keyring``（可选，不强制依赖）则使用系统钥匙串；
- 都不可用时 ``backend_available() == False``，设置保持数据库明文，迁移接口返回 409。

工作方式（``credential_store_mode=os`` 时启用）：
- 落库前把敏感字段替换为引用 ``__os_secret__:<name>``，密文存 ``app_meta.os_secrets_v1``；
- 读取时（``load_overrides`` / MCP 配置加载）透明解回明文，调用方无感知；
- 迁移（``migrate_to_os``）只做已有明文的转换，幂等；切回 db（``migrate_to_db``）把
  引用解回明文并清空密文。

局限（设计稿已知）：同用户进程可调用 DPAPI 解密，只防其他用户/离线磁盘/DB 备份；
``.env.local`` 与 ``data_dir/.api_token`` 是文件型部署密钥，不在此模块范围。
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import sys
import threading

logger = logging.getLogger(__name__)

SECRET_REF_PREFIX = "__os_secret__:"
META_KEY = "os_secrets_v1"
_KEYRING_SERVICE = "zhiwen"
_ENTROPY_PREFIX = b"zhiwen-secret-store-v1:"

_backend = None
_backend_lock = threading.Lock()


# ---------------- 引用与名称工具 ----------------


def make_ref(name: str) -> str:
    return f"{SECRET_REF_PREFIX}{name}"


def is_ref(value) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(SECRET_REF_PREFIX)
        and len(value) > len(SECRET_REF_PREFIX)
    )


def ref_name(value) -> str:
    return value[len(SECRET_REF_PREFIX):] if is_ref(value) else ""


def _is_secret_key(key: str) -> bool:
    """与 runtime_config._hash_secret_key 同口径（避免循环 import）。"""
    lowered = str(key or "").lower()
    return lowered.endswith("api_key") or any(
        word in lowered for word in ("secret", "password", "token")
    )


def _is_sensitive_header(name: str) -> bool:
    from .runtime_config import is_sensitive_header

    return bool(is_sensitive_header(name))


def _is_mcp_secret_key(key: str) -> bool:
    from .mcp_secrets import is_secret_key

    return bool(is_secret_key(key))


# ---------------- 后端：Windows DPAPI / 可选 keyring ----------------


class _UnavailableBackend:
    name = "none"

    def available(self) -> bool:
        return False

    def put(self, name: str, plaintext: str) -> str:  # pragma: no cover - 不会走到
        raise RuntimeError("OS 凭据库不可用")

    def get(self, name: str, token: str) -> str:  # pragma: no cover - 不会走到
        raise RuntimeError("OS 凭据库不可用")


class _DpapiBackend:
    """Windows DPAPI（CryptProtectData / CryptUnprotectData），用户作用域。"""

    name = "dpapi"
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    def __init__(self) -> None:
        self._loaded = False
        self._ok = False
        self._crypt32 = None
        self._kernel32 = None
        self._wintypes = None
        self._ctypes = None
        self._blob_cls = None

    def _load(self) -> bool:
        if self._loaded:
            return self._ok
        self._loaded = True
        if sys.platform != "win32":
            return False
        try:
            import ctypes
            from ctypes import wintypes

            crypt32 = ctypes.windll.crypt32
            kernel32 = ctypes.windll.kernel32

            class _DATA_BLOB(ctypes.Structure):
                _fields_ = [
                    ("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char)),
                ]

            crypt32.CryptProtectData.argtypes = [
                ctypes.POINTER(_DATA_BLOB),
                wintypes.LPCWSTR,
                ctypes.POINTER(_DATA_BLOB),
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(_DATA_BLOB),
            ]
            crypt32.CryptProtectData.restype = wintypes.BOOL
            crypt32.CryptUnprotectData.argtypes = [
                ctypes.POINTER(_DATA_BLOB),
                ctypes.POINTER(wintypes.LPWSTR),
                ctypes.POINTER(_DATA_BLOB),
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(_DATA_BLOB),
            ]
            crypt32.CryptUnprotectData.restype = wintypes.BOOL
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            kernel32.GetLastError.restype = wintypes.DWORD

            self._ctypes = ctypes
            self._wintypes = wintypes
            self._crypt32 = crypt32
            self._kernel32 = kernel32
            self._blob_cls = _DATA_BLOB
            self._ok = True
        except Exception as exc:  # noqa: BLE001
            logger.debug("DPAPI 不可用：%s", exc)
            self._ok = False
        return self._ok

    def available(self) -> bool:
        return self._load()

    def _blob(self, data: bytes):
        ctypes = self._ctypes
        size = max(1, len(data))
        buf = ctypes.create_string_buffer(data, size) if data else ctypes.create_string_buffer(1)
        blob = self._blob_cls(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        return blob, buf

    def _entropy(self, name: str) -> bytes:
        return _ENTROPY_PREFIX + name.encode("utf-8", errors="replace")

    def _last_error(self) -> int:
        try:
            return int(self._kernel32.GetLastError())
        except Exception:  # noqa: BLE001
            return 0

    def put(self, name: str, plaintext: str) -> str:
        if not self._load():
            raise RuntimeError("DPAPI 不可用")
        ctypes = self._ctypes
        data = plaintext.encode("utf-8")
        in_blob, _keep_in = self._blob(data)
        entropy, _keep_ent = self._blob(self._entropy(name))
        out_blob = self._blob_cls()
        ok = self._crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "zhiwen",
            ctypes.byref(entropy),
            None,
            None,
            self._CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError(f"CryptProtectData 失败（GetLastError={self._last_error()}）")
        try:
            raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                self._kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
        return base64.b64encode(raw).decode("ascii")

    def get(self, name: str, token: str) -> str:
        if not self._load():
            raise RuntimeError("DPAPI 不可用")
        ctypes = self._ctypes
        try:
            raw = base64.b64decode(token or "", validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"密文格式无效：{exc}") from exc
        in_blob, _keep_in = self._blob(raw)
        entropy, _keep_ent = self._blob(self._entropy(name))
        out_blob = self._blob_cls()
        ok = self._crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(entropy),
            None,
            None,
            self._CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise OSError(f"CryptUnprotectData 失败（GetLastError={self._last_error()}）")
        try:
            data = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            if out_blob.pbData:
                self._kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
        return data.decode("utf-8", errors="replace")


class _KeyringBackend:
    """可选 keyring 后端（仅当环境已安装 keyring 且系统后端可用时启用）。"""

    name = "keyring"

    def __init__(self) -> None:
        self._loaded = False
        self._ok = False

    def _load(self) -> bool:
        if self._loaded:
            return self._ok
        self._loaded = True
        try:
            import keyring

            kr = keyring.get_keyring()
            cls_name = type(kr).__name__.lower()
            self._ok = bool(kr) and "fail" not in cls_name and "null" not in cls_name
        except Exception:  # noqa: BLE001 - keyring 未安装或初始化失败
            self._ok = False
        return self._ok

    def available(self) -> bool:
        return self._load()

    def put(self, name: str, plaintext: str) -> str:
        if not self._load():
            raise RuntimeError("keyring 不可用")
        import keyring

        keyring.set_password(_KEYRING_SERVICE, name, plaintext)
        return ""

    def get(self, name: str, token: str) -> str:
        if not self._load():
            raise RuntimeError("keyring 不可用")
        import keyring

        value = keyring.get_password(_KEYRING_SERVICE, name)
        if value is None:
            raise KeyError(f"keyring 中缺少密钥 {name}")
        return value


def get_backend():
    global _backend
    if _backend is not None:
        return _backend
    with _backend_lock:
        if _backend is not None:
            return _backend
        for cls in (_DpapiBackend, _KeyringBackend):
            try:
                inst = cls()
                if inst.available():
                    _backend = inst
                    return _backend
            except Exception as exc:  # noqa: BLE001
                logger.debug("探测凭据库后端 %s 失败：%s", cls.__name__, exc)
        _backend = _UnavailableBackend()
        return _backend


def backend_available() -> bool:
    try:
        return bool(get_backend().available())
    except Exception:  # noqa: BLE001
        return False


def backend_name() -> str:
    backend = get_backend()
    return backend.name if backend.available() else "none"


def set_backend_for_tests(backend) -> None:
    """测试注入假后端；传 None 恢复自动探测。"""
    global _backend
    _backend = backend


def reset_backend() -> None:
    global _backend
    _backend = None


# ---------------- app_meta 密文存储 ----------------


def _repo():
    from .db import repository

    return repository


def _load_meta(db) -> dict:
    raw = _repo().get_meta(db, META_KEY)
    if not raw:
        return {"v": 1, "backend": "", "items": {}}
    try:
        parsed = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {"v": 1, "backend": "", "items": {}}
    if not isinstance(parsed, dict):
        return {"v": 1, "backend": "", "items": {}}
    items = parsed.get("items")
    if not isinstance(items, dict):
        items = {}
    return {
        "v": 1,
        "backend": str(parsed.get("backend") or ""),
        "items": {str(k): str(v or "") for k, v in items.items()},
    }


def _save_meta(db, store: dict) -> None:
    _repo().set_meta(
        db,
        META_KEY,
        json.dumps(
            {
                "v": 1,
                "backend": str(store.get("backend") or backend_name()),
                "items": store.get("items") or {},
            },
            ensure_ascii=False,
        ),
    )


def _clear_meta(db) -> None:
    _repo().set_meta(
        db,
        META_KEY,
        json.dumps({"v": 1, "backend": backend_name(), "items": {}}, ensure_ascii=False),
    )


def _store_many(db, mapping: dict[str, str]) -> None:
    if not mapping:
        return
    backend = get_backend()
    if not backend.available():
        raise RuntimeError("OS 凭据库不可用")
    store = _load_meta(db)
    if store.get("backend") and store["backend"] != backend.name:
        # 后端切换（如 dpapi ↔ keyring）：旧密文无法用新后端解密，丢弃旧条目
        store["items"] = {}
    store["backend"] = backend.name
    items = store["items"]
    for name, plaintext in mapping.items():
        if is_ref(plaintext):
            continue
        token = backend.put(name, plaintext)
        items[name] = token or ""
    _save_meta(db, store)


def _decrypt_map(db, names: list[str]) -> dict[str, str]:
    unique = sorted({n for n in names if n})
    if not unique:
        return {}
    store = _load_meta(db)
    items = store.get("items") or {}
    backend = get_backend()
    out: dict[str, str] = {}
    for name in unique:
        if name not in items:
            logger.warning("密钥引用 %s 在 OS 凭据库中不存在", name)
            out[name] = ""
            continue
        try:
            out[name] = backend.get(name, items[name])
        except Exception as exc:  # noqa: BLE001 - 解密失败按空值处理，不泄露引用串
            logger.warning("密钥 %s 解密失败：%s", name, exc)
            out[name] = ""
    return out


# ---------------- runtime_overrides 编解码 ----------------


def _collect_override_refs(data) -> list[str]:
    if not isinstance(data, dict):
        return []
    refs: list[str] = []
    for key, value in data.items():
        if _is_secret_key(key) and is_ref(value):
            refs.append(ref_name(value))
    for list_key in ("providers", "embedding_models", "reranker_models"):
        items = data.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            api_key = item.get("api_key")
            if is_ref(api_key):
                refs.append(ref_name(api_key))
            if list_key == "providers":
                headers = item.get("headers")
                if isinstance(headers, dict):
                    for hname, hval in headers.items():
                        if _is_sensitive_header(hname) and is_ref(hval):
                            refs.append(ref_name(hval))
    return refs


def _collect_mcp_refs(servers) -> list[str]:
    if not isinstance(servers, list):
        return []
    refs: list[str] = []
    for server in servers:
        if not isinstance(server, dict):
            continue
        for field in ("env", "headers"):
            values = server.get(field)
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if _is_mcp_secret_key(key) and is_ref(value):
                    refs.append(ref_name(value))
    return refs


def encode_overrides(db, data: dict) -> dict:
    """返回副本：敏感字段的明文替换为引用并加密写入 OS 凭据库。"""
    if not isinstance(data, dict):
        return data
    out = copy.deepcopy(data)
    secrets: dict[str, str] = {}
    for key, value in list(out.items()):
        if _is_secret_key(key) and isinstance(value, str) and value.strip() and not is_ref(value):
            name = f"overrides:{key}"
            secrets[name] = value
            out[key] = make_ref(name)
    for list_key in ("providers", "embedding_models", "reranker_models"):
        items = out.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            ident = str(item.get("id") or "").strip()
            if not ident:
                continue
            api_key = item.get("api_key")
            if isinstance(api_key, str) and api_key.strip() and not is_ref(api_key):
                name = f"{list_key}:{ident}:api_key"
                secrets[name] = api_key
                item["api_key"] = make_ref(name)
            if list_key == "providers":
                headers = item.get("headers")
                if isinstance(headers, dict):
                    for hname in list(headers.keys()):
                        hval = headers.get(hname)
                        if (
                            isinstance(hval, str)
                            and hval.strip()
                            and not is_ref(hval)
                            and _is_sensitive_header(hname)
                        ):
                            name = f"providers:{ident}:header:{hname}"
                            secrets[name] = hval
                            headers[hname] = make_ref(name)
    if secrets:
        _store_many(db, secrets)
    return out


def decode_overrides(db, data: dict) -> dict:
    """返回副本：把引用解回明文（引用缺失/解密失败按空串处理）。"""
    if not isinstance(data, dict):
        return data
    refs = _collect_override_refs(data)
    if not refs:
        return copy.deepcopy(data)
    mapping = _decrypt_map(db, refs)
    out = copy.deepcopy(data)

    def _resolve(value):
        if is_ref(value):
            return mapping.get(ref_name(value), "")
        return value

    for key in list(out.keys()):
        if _is_secret_key(key) and is_ref(out.get(key)):
            out[key] = _resolve(out[key])
    for list_key in ("providers", "embedding_models", "reranker_models"):
        items = out.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if is_ref(item.get("api_key")):
                item["api_key"] = _resolve(item["api_key"])
            if list_key == "providers":
                headers = item.get("headers")
                if isinstance(headers, dict):
                    for hname in list(headers.keys()):
                        if is_ref(headers.get(hname)):
                            headers[hname] = _resolve(headers[hname])
    return out


# ---------------- MCP 服务器配置编解码 ----------------


def encode_mcp_servers(db, servers: list[dict]) -> list[dict]:
    if not isinstance(servers, list):
        return servers
    out = copy.deepcopy(servers)
    secrets: dict[str, str] = {}
    for server in out:
        if not isinstance(server, dict):
            continue
        sid = str(server.get("id") or "").strip()
        if not sid:
            continue
        for field, tag in (("env", "env"), ("headers", "header")):
            values = server.get(field)
            if not isinstance(values, dict):
                continue
            for key in list(values.keys()):
                value = values.get(key)
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or is_ref(value)
                    or not _is_mcp_secret_key(key)
                ):
                    continue
                name = f"mcp:{sid}:{tag}:{key}"
                secrets[name] = value
                values[key] = make_ref(name)
    if secrets:
        _store_many(db, secrets)
    return out


def decode_mcp_servers(db, servers: list[dict]) -> list[dict]:
    if not isinstance(servers, list):
        return servers
    refs = _collect_mcp_refs(servers)
    if not refs:
        return copy.deepcopy(servers)
    mapping = _decrypt_map(db, refs)
    out = copy.deepcopy(servers)
    for server in out:
        if not isinstance(server, dict):
            continue
        for field in ("env", "headers"):
            values = server.get(field)
            if not isinstance(values, dict):
                continue
            for key, value in list(values.items()):
                if is_ref(value):
                    values[key] = mapping.get(ref_name(value), "")
    return out


# ---------------- 统计 / 迁移 / 清理 ----------------


def _scan_overrides(data) -> tuple[int, int]:
    """返回 (明文密钥数, 引用数)。"""
    if not isinstance(data, dict):
        return 0, 0
    plain = refs = 0
    for key, value in data.items():
        if not _is_secret_key(key) or not isinstance(value, str):
            continue
        if is_ref(value):
            refs += 1
        elif value.strip():
            plain += 1
    for list_key in ("providers", "embedding_models", "reranker_models"):
        items = data.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            api_key = item.get("api_key")
            if isinstance(api_key, str):
                if is_ref(api_key):
                    refs += 1
                elif api_key.strip():
                    plain += 1
            if list_key == "providers":
                headers = item.get("headers")
                if isinstance(headers, dict):
                    for hname, hval in headers.items():
                        if not _is_sensitive_header(hname) or not isinstance(hval, str):
                            continue
                        if is_ref(hval):
                            refs += 1
                        elif hval.strip():
                            plain += 1
    return plain, refs


def _scan_mcp(servers) -> tuple[int, int]:
    if not isinstance(servers, list):
        return 0, 0
    plain = refs = 0
    for server in servers:
        if not isinstance(server, dict):
            continue
        for field in ("env", "headers"):
            values = server.get(field)
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if not _is_mcp_secret_key(key) or not isinstance(value, str):
                    continue
                if is_ref(value):
                    refs += 1
                elif value.strip():
                    plain += 1
    return plain, refs


def _parse_json(raw, expect_type):
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    return parsed if isinstance(parsed, expect_type) else None


def store_status(db, settings=None) -> dict:
    """凭据库状态（不含任何密钥值）：后端、模式、明文/引用计数、密文条目数。"""
    mode = "db"
    try:
        if settings is not None:
            from .runtime_config import effective_or

            mode = str(effective_or(settings, "credential_store_mode", "db") or "db").strip().lower()
        else:
            from .runtime_config import get_overrides

            mode = str(get_overrides().get("credential_store_mode") or "db").strip().lower()
    except Exception:  # noqa: BLE001
        mode = "db"
    if mode not in ("db", "os"):
        mode = "db"
    backend = get_backend()
    available = bool(backend.available())
    raw_ov = _repo().get_meta(db, "runtime_overrides")
    raw_mcp = _repo().get_meta(db, "mcp_servers")
    ov_data = _parse_json(raw_ov, dict) or {}
    mcp_data = _parse_json(raw_mcp, list) or []
    ov_plain, ov_refs = _scan_overrides(ov_data)
    mcp_plain, mcp_refs = _scan_mcp(mcp_data)
    store = _load_meta(db)
    return {
        "available": available,
        "backend": backend.name if available else "none",
        "mode": mode,
        "plaintext": {
            "overrides": ov_plain,
            "mcp_servers": mcp_plain,
            "total": ov_plain + mcp_plain,
        },
        "refs": {
            "overrides": ov_refs,
            "mcp_servers": mcp_refs,
            "total": ov_refs + mcp_refs,
        },
        "stored_secrets": len(store.get("items") or {}),
        "scope_note": (
            "仅迁移 app_meta 中的设置密钥（API Key/供应商/嵌入重排模型）与 MCP 服务器 "
            "env/headers 密钥；.env.local 与 data_dir/.api_token 仍由文件权限保护。"
        ),
    }


def migrate_mcp_to_os(db) -> int:
    """把 mcp_servers 里的明文密钥迁到 OS 凭据库，返回迁移数量。"""
    if not backend_available():
        return 0
    raw = _repo().get_meta(db, "mcp_servers")
    servers = _parse_json(raw, list)
    if servers is None:
        return 0
    plain_before, _ = _scan_mcp(servers)
    if plain_before == 0:
        return 0
    encoded = encode_mcp_servers(db, servers)
    if encoded != servers:
        _repo().set_meta(db, "mcp_servers", json.dumps(encoded, ensure_ascii=False))
    return plain_before


def migrate_to_os(db) -> dict:
    """把数据库里的明文密钥全部迁移到 OS 凭据库（幂等）。"""
    if not backend_available():
        raise RuntimeError("OS 凭据库不可用")
    migrated = {"overrides": 0, "mcp_servers": 0}
    raw = _repo().get_meta(db, "runtime_overrides")
    data = _parse_json(raw, dict)
    if data is not None:
        plain_before, _ = _scan_overrides(data)
        encoded = encode_overrides(db, data)
        if encoded != data:
            _repo().set_meta(db, "runtime_overrides", json.dumps(encoded, ensure_ascii=False))
        migrated["overrides"] = plain_before
    migrated["mcp_servers"] = migrate_mcp_to_os(db)
    gc_orphans(db)
    return migrated


def migrate_to_db(db) -> dict:
    """把 OS 凭据库里的引用解回明文写回数据库，并清空密文（切回 db 模式用）。"""
    decoded = {"overrides": 0, "mcp_servers": 0}
    raw = _repo().get_meta(db, "runtime_overrides")
    data = _parse_json(raw, dict)
    if data is not None:
        _, refs_before = _scan_overrides(data)
        if refs_before:
            plain = decode_overrides(db, data)
            _repo().set_meta(db, "runtime_overrides", json.dumps(plain, ensure_ascii=False))
            decoded["overrides"] = refs_before
    raw_mcp = _repo().get_meta(db, "mcp_servers")
    servers = _parse_json(raw_mcp, list)
    if servers is not None:
        _, refs_before = _scan_mcp(servers)
        if refs_before:
            plain = decode_mcp_servers(db, servers)
            _repo().set_meta(db, "mcp_servers", json.dumps(plain, ensure_ascii=False))
            decoded["mcp_servers"] = refs_before
    _clear_meta(db)
    return decoded


def gc_orphans(db) -> int:
    """删除 os_secrets_v1 中不再被引用的密文条目，返回清理数量。"""
    store = _load_meta(db)
    items = store.get("items") or {}
    if not items:
        return 0
    live: set[str] = set()
    data = _parse_json(_repo().get_meta(db, "runtime_overrides"), dict)
    if data is not None:
        live.update(_collect_override_refs(data))
    servers = _parse_json(_repo().get_meta(db, "mcp_servers"), list)
    if servers is not None:
        live.update(_collect_mcp_refs(servers))
    orphans = [key for key in items if key not in live]
    if not orphans:
        return 0
    for key in orphans:
        items.pop(key, None)
    _save_meta(db, store)
    return len(orphans)
