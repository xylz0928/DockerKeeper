# 密钥存储：方案 B —— AES-GCM 加密落盘，master key 走 env（SECRET_KEY），
# env 缺省时退化为本地 .master.key 文件并告警。密文可随备份扩散，明文不可。
import base64
import json
import os
import secrets as pysecrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NONCE_LEN = 12
_KEY_LEN = 32


class SecretStore:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, "secrets.json")
        self.key = self._load_key()
        self._data = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self._data = json.load(f)

    # ---------- master key ----------
    def _load_key(self) -> bytes:
        envk = (os.environ.get("SECRET_KEY") or "").strip()
        if envk:
            for decoder in (
                lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)),
                lambda s: bytes.fromhex(s),
            ):
                try:
                    k = decoder(envk)
                    if len(k) == _KEY_LEN:
                        return k
                except Exception:
                    continue
            raise RuntimeError("SECRET_KEY 必须是 32 字节的 base64url 或 hex 编码")
        os.makedirs(self.data_dir, exist_ok=True)
        key_path = os.path.join(self.data_dir, ".master.key")
        if os.path.exists(key_path):
            with open(key_path, encoding="utf-8") as f:
                return base64.urlsafe_b64decode(f.read().strip())
        k = os.urandom(_KEY_LEN)
        with open(key_path, "w", encoding="utf-8") as f:
            f.write(base64.urlsafe_b64encode(k).decode())
        os.chmod(key_path, 0o600)
        print(
            "[dockerkeeper] WARN: SECRET_KEY 环境变量未设置，已生成本地密钥文件 "
            f"{key_path}；建议改为 env 注入（密钥文件本身不参与备份）"
        )
        return k

    # ---------- CRUD ----------
    def put(self, plaintext: str) -> str:
        ref = "sk_" + pysecrets.token_urlsafe(18)
        nonce = os.urandom(_NONCE_LEN)
        aad = ref.encode()
        ct = AESGCM(self.key).encrypt(nonce, plaintext.encode(), aad)
        self._data[ref] = base64.b64encode(nonce + ct).decode()
        self._save()
        return ref

    def get(self, ref: str | None) -> str | None:
        if not ref:
            return None
        blob = self._data.get(ref)
        if not blob:
            return None
        raw = base64.b64decode(blob)
        try:
            return AESGCM(self.key).decrypt(raw[:_NONCE_LEN], raw[_NONCE_LEN:], ref.encode()).decode()
        except Exception:
            return None

    def delete(self, ref: str | None) -> None:
        if ref and ref in self._data:
            del self._data[ref]
            self._save()

    def _save(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
