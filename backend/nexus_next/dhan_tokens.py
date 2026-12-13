"""Account-bound Dhan Web token rotation on the private broker host only."""

import base64
from datetime import datetime, timedelta
from hashlib import sha256
import json
import sys

import httpx

from .domain import IST, utcstamp


def expiration(token):
    # This unverified timestamp schedules a refresh. It never authenticates the user.
    try:
        part = token.split(".")[1]
        stamp = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"]
        return datetime.fromtimestamp(int(stamp), IST)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OSError, OverflowError):
        return None


def credential_state(token):
    if not token:
        return "missing"
    expiry = expiration(token)
    if not expiry:
        return "present, expiry unknown"
    return "expired" if expiry <= datetime.now(IST) else "present, expiry in future"


class WindowsVault:
    """A generic credential in the signed-in user's local Windows Credential Manager."""

    def __init__(self, client_id):
        if sys.platform != "win32":
            raise ValueError("Remembering a token requires Windows. Use --auto-renew in memory on this host.")
        import ctypes as ct
        from ctypes import wintypes as wt

        class Credential(ct.Structure):
            _fields_ = [
                ("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR),
                ("Comment", wt.LPWSTR), ("LastWritten", wt.FILETIME),
                ("CredentialBlobSize", wt.DWORD), ("CredentialBlob", ct.c_void_p),
                ("Persist", wt.DWORD), ("AttributeCount", wt.DWORD),
                ("Attributes", ct.c_void_p), ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR),
            ]

        dll = ct.WinDLL("advapi32.dll", use_last_error=True)
        ptr = ct.POINTER(Credential)
        dll.CredWriteW.argtypes = (ptr, wt.DWORD)
        dll.CredReadW.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.POINTER(ptr))
        dll.CredDeleteW.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD)
        dll.CredFree.argtypes = (ct.c_void_p,)
        dll.CredFree.restype = None
        self.lib, self.ct, self.record = dll, ct, Credential
        self.target = "NexusTrade/Dhan/" + sha256(client_id.encode()).hexdigest()[:24]

    def load(self):
        pointer = self.ct.POINTER(self.record)()
        if not self.lib.CredReadW(self.target, 1, 0, self.ct.byref(pointer)):
            if self.ct.get_last_error() == 1168:  # ERROR_NOT_FOUND
                return None
            raise OSError("Unable to open Windows Credential Manager")
        try:
            row = pointer.contents
            return self.ct.string_at(row.CredentialBlob, row.CredentialBlobSize).decode("ascii")
        finally:
            self.lib.CredFree(pointer)

    def save(self, token):
        raw = token.encode("ascii")
        if not 0 < len(raw) <= 2560:
            raise ValueError("Token cannot be stored in Windows Credential Manager")
        buffer = self.ct.create_string_buffer(raw)
        credential = self.record(Type=1, TargetName=self.target, UserName="NexusTrade", Persist=2,
                                 CredentialBlobSize=len(raw), CredentialBlob=self.ct.addressof(buffer))
        try:
            if not self.lib.CredWriteW(self.ct.byref(credential), 0):
                raise OSError("Windows Credential Manager write failed")
        finally:
            self.ct.memset(buffer, 0, len(raw))

    def forget(self):
        if not self.lib.CredDeleteW(self.target, 1, 0) and self.ct.get_last_error() != 1168:
            raise OSError("Windows Credential Manager removal failed")


class DhanSession:
    """Refresh a still-active Web token before expiry, even on exchange holidays."""

    def __init__(self, account, *, automatic=False, vault=None):
        self.account = account
        self.automatic = automatic or vault is not None
        self.vault = vault
        self.expiry = expiration(account.headers["access-token"])
        self.saved = False
        self.verified = False
        self.renewed_at = self.retry_at = self.save_retry = None
        self.error = None

    def broker_error(self, exc):
        if not isinstance(exc, httpx.HTTPStatusError):
            return
        response = exc.response
        if response.request.url.host != "api.dhan.co":
            return
        if response.status_code == 401:
            self.verified, self.error, self.retry_at = False, "sign_in", None

    def status(self, now):
        if self.expiry and now >= self.expiry:
            state = "expired"
        elif self.error:
            state = self.error
        elif self.automatic and not self.expiry:
            state = "expiry_unknown"
        else:
            state = "automatic" if self.automatic else "manual"
        return {"state": state, "automatic": self.automatic,
                "expires_at": utcstamp(self.expiry) if self.expiry else None,
                "renewed_at": utcstamp(self.renewed_at) if self.renewed_at else None,
                "retry_at": utcstamp(self.retry_at) if self.retry_at else None,
                "storage": "windows" if self.saved else "save_failed" if self.save_retry else "memory"}

    def due(self, now):
        local = now.astimezone(IST)
        premarket = 7 <= local.hour < 9 and self.expiry and self.expiry <= local.replace(hour=18)
        return bool(self.automatic and self.expiry and self.expiry > now
                    and (self.expiry - now <= timedelta(hours=4) or premarket)
                    and (not self.retry_at or now >= self.retry_at))

    def persist(self, now):
        if self.vault and self.verified and not self.saved and (not self.save_retry or now >= self.save_retry):
            try:
                self.vault.save(self.account.headers["access-token"])
                self.saved, self.save_retry = True, None
            except (OSError, ValueError):
                # In-memory protection still works if the OS vault is locked.
                self.save_retry = now + timedelta(minutes=5)

    async def maintain(self, now):
        if self.expiry and now >= self.expiry:
            raise ValueError("Dhan Web sign-in required")
        if not self.automatic:
            return
        account = self.account
        if not self.verified:
            try:
                account.check_identity(await account.read("fundlimit"), required=True)
            except httpx.HTTPStatusError as exc:
                self.broker_error(exc)
                raise
            self.verified = True
            if self.error == "sign_in":
                self.error = None
        if self.due(now):
            try:
                response = await account.http.get("https://api.dhan.co/v2/RenewToken",
                    headers={"access-token": account.headers["access-token"], "dhanClientId": account.client_id},
                    follow_redirects=False)
                response.raise_for_status()
                value = response.json()
                account.check_identity(value, required=True)
                new = value.get("accessToken")
                if not isinstance(new, str) or not new or new == account.headers["access-token"] or any(
                        not 33 <= ord(c) <= 126 for c in new):
                    raise ValueError("Unexpected renewal result")
                end = expiration(new)
                if not end:
                    end = datetime.fromisoformat(value["expiryTime"])
                    if end.tzinfo is None:
                        end = end.replace(tzinfo=IST)
                if not now < end <= now + timedelta(hours=24, minutes=5) or end <= self.expiry:
                    raise ValueError("Unusable renewed token lifetime")
                account.headers["access-token"] = new
                self.expiry, self.renewed_at = end, now
                self.error = self.retry_at = self.save_retry = None
                self.saved = False
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                # Never log response bodies, tokens, headers or server-provided messages.
                # A lost reply may have invalidated the old token. Check identity again.
                self.verified = False
                self.error = "renewal_failed"
                self.retry_at = now + timedelta(minutes=5)
        self.persist(now)
