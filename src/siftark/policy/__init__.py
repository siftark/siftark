"""政策引擎：policy.json 加载、权限快照、敏感调用点闸门、网络/凭证守卫。

对应铁律 1（ASR/视觉须明示授权）、铁律 3（凭证只从 ~/.secrets/ 读）、
铁律 5（本地服务仅白名单、外抓禁内网）。后续任务卡（任务队列、ASR
调用点、抓取器）经本包做程序化闸门，而不是靠 AI 自觉。
"""

from siftark.policy.default import DEFAULT_POLICY_DICT, write_default_policy
from siftark.policy.engine import (
    KNOWN_SCOPES,
    PermissionsDefault,
    PermissionSnapshot,
    Policy,
    PolicyEngine,
    PolicyLoadError,
    load_policy,
)
from siftark.policy.gate import PermissionDenied, permission_scope, require_permission
from siftark.policy.local_decision_model import LocalDecisionModelOptions
from siftark.policy.network import NetworkForbidden, NetworkGuard
from siftark.policy.schema import POLICY_SCHEMA, POLICY_SCHEMA_VERSION
from siftark.policy.secrets import (
    ALLOWED_ENV_SECRETS,
    DEFAULT_SECRETS_DIR,
    KeychainBackend,
    MacOSKeychainBackend,
    SecretRefError,
    default_secrets_dir,
    read_secret,
    resolve_env_secret,
    secret_is_available,
    write_secret,
)

__all__ = [
    "ALLOWED_ENV_SECRETS",
    "DEFAULT_POLICY_DICT",
    "DEFAULT_SECRETS_DIR",
    "KNOWN_SCOPES",
    "KeychainBackend",
    "LocalDecisionModelOptions",
    "MacOSKeychainBackend",
    "NetworkForbidden",
    "NetworkGuard",
    "PermissionsDefault",
    "PermissionDenied",
    "PermissionSnapshot",
    "Policy",
    "PolicyEngine",
    "PolicyLoadError",
    "POLICY_SCHEMA",
    "POLICY_SCHEMA_VERSION",
    "SecretRefError",
    "default_secrets_dir",
    "load_policy",
    "permission_scope",
    "read_secret",
    "require_permission",
    "resolve_env_secret",
    "secret_is_available",
    "write_default_policy",
    "write_secret",
]
