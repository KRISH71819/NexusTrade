"""Local, interactive Windows sign-in for the account-only Dhan dashboard."""

import asyncio
import subprocess
import sys
from pathlib import Path

import httpx

from nexus_next.data.dhan import DhanAccount
from nexus_next.dhan_tokens import WindowsVault, credential_state
from nexus_next.live import environment
from nexus_next.settings import Settings


async def check(client, token):
    if not token or credential_state(token) == "expired" or not token.isascii() or not token.isprintable():
        return "Enter a current Dhan Web token."
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as http:
        account = DhanAccount(http, client, token)
        try:
            account.check_identity(await account.read("fundlimit"), required=True)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 401):
                return "Dhan rejected this token. Refresh Dhan Web and generate a new token."
            return "Dhan is unavailable. Try again shortly."
        except (httpx.HTTPError, ValueError, TypeError):
            return "Could not verify the Dhan account. Check your connection and client ID."
    return None


def main():
    import tkinter as tk
    from tkinter import ttk
    cfg = Settings.load()
    client = environment().get("DHAN_CLIENT_ID")
    if cfg.hosted or not cfg.mongo or not client or sys.platform != "win32":
        raise SystemExit("Use the private Windows account computer.")
    root = tk.Tk()
    root.title("NexusTrade | Dhan account access")
    panel = ttk.Frame(root, padding=24)
    panel.grid()
    ttk.Label(panel, text="Connect Dhan to NexusTrade", font=("Segoe UI", 15, "bold")).grid(sticky="w")
    ttk.Label(panel, text="Account controls only. This worker cannot submit strategy orders.").grid(sticky="w", pady=8)
    ttk.Label(panel, text="Paste the full access token from Dhan Web").grid(sticky="w")
    entry = ttk.Entry(panel, show="*", width=62, exportselection=False)
    entry.grid(sticky="ew", pady=6)
    status = ttk.Label(panel, wraplength=395, text="Saved in Windows Credential Manager after Dhan verifies your account.")
    status.grid(sticky="w", pady=6)

    def submit(event=None):
        secret = entry.get().strip()
        entry.delete(0, "end")
        button.configure(state="disabled")
        status.configure(text="Checking your account with Dhan…")
        root.update_idletasks()
        try:
            problem = asyncio.run(check(client, secret))
            if problem:
                status.configure(text=problem)
                return
            WindowsVault(client).save(secret)
            python = Path(sys.executable).with_name("pythonw.exe")
            subprocess.Popen([str(python), "-B", "-m", "nexus_next.dhan_dashboard", "--remember-token"],
                             cwd=Path(__file__).resolve().parent, creationflags=subprocess.CREATE_NO_WINDOW)
            status.configure(text="Token verified and saved. Check the Dhan tab for connection status. You can close this window.")
            entry.configure(state="disabled")
        except (OSError, ValueError):
            status.configure(text="Unable to save the token or start the local worker.")
        finally:
            if entry.instate(["!disabled"]):
                button.configure(state="normal")
                entry.focus_set()

    button = ttk.Button(panel, text="Verify and connect", command=submit)
    button.grid(sticky="e", pady=6)
    entry.bind("<Return>", submit)
    entry.focus_set()
    root.mainloop()


if __name__ == "__main__":
    main()
