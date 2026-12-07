# -*- coding: utf-8 -*-
"""WorkBuddy 截图行为补丁工具 v4（双击即用，自动探测安装目录）

自动探测顺序：
  1. 注册表卸载信息（HKLM/HKCU Uninstall 的 DisplayName 含 WorkBuddy → InstallLocation）
  2. 常见安装路径（%LOCALAPPDATA%\\Programs\\workbuddy、Program Files 等）
  3. 都找不到时点【重新定位目录】手动选择（选含 versions 的根目录或直接选版本目录）
找到后在 versions\\<版本号> 里取语义版本最新的一个。

补丁项：
  P1 截图后不自动插入输入框（common-DDrUbH8D.js）
  P2 截图后不把窗口拽回前台（im-window-host.js）
注意：补丁目标串是对 5.12.3 版抓取的；其它版本若代码变了会显示"目标串不存在"，
工具会跳过该项、不会破坏文件。

原理（实测确认）：
  - Electron asar 完整性校验开启：改 asar 必须重算文件 integrity + 头 JSON sha256，
    并同步 WorkBuddy-app.exe 内嵌的头哈希（等长 64 hex）。
  - 顶层启动器 WorkBuddy.exe 用 WinVerifyTrust 验 app.exe 签名，改 exe 后双击图标闪退，
    补丁版必须用【启动】按钮直接运行 WorkBuddy-app.exe。
"""
import hashlib
import json
import os
import queue
import shutil
import struct
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog
import winreg

PROC = "WorkBuddy-app.exe"
MANIFEST_MARK = b'[{"file":"resources'

PATCHES = {
    "P1": ("/renderer/assets/common-DDrUbH8D.js",
           b"i.onExternalCapture(t=>s(t,e))",
           b"i.onExternalCapture(t=>void 0)",
           "截图后不自动插入输入框"),
    "P2": ("/main/im-window-host.js",
           b"bringBusinessWindowToFront(e){try{e.isMinimized()&&e.restore(),process.platform===`darwin`?x.app.focus({steal:!0}):e.show(),e.moveTop(),e.focus()}catch(e){i.l.warn(`[screenshot] bring window to front failed: ${e.message}`)}}",
           b"bringBusinessWindowToFront(e){/* disabled: no bring-to-front on screenshot settle */                                                                                                                                           }",
           "截图后不把窗口拽回前台"),
}

CTX = {"ver": None, "root": None, "asar": None, "exe": None}
log_q = queue.Queue()


# ---------------- 目录探测 ----------------
def _valid_verdir(d):
    return (os.path.isfile(os.path.join(d, "WorkBuddy-app.exe"))
            and os.path.isfile(os.path.join(d, "resources", "app.asar")))


def _semver_key(name):
    parts = []
    for seg in name.replace("-", ".").split("."):
        try:
            parts.append(int(seg))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def list_versions(root):
    vdir = os.path.join(root, "versions")
    out = []
    if os.path.isdir(vdir):
        for name in os.listdir(vdir):
            d = os.path.join(vdir, name)
            if _valid_verdir(d):
                out.append((name, d))
    out.sort(key=lambda x: _semver_key(x[0]), reverse=True)
    return out


def _registry_roots():
    roots = []
    bases = [
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, 0, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, view, base in bases:
        try:
            with winreg.OpenKey(hive, base, 0, winreg.KEY_READ | view) as k:
                i = 0
                while True:
                    try:
                        sub = winreg.EnumKey(k, i)
                        i += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(k, sub) as sk:
                            try:
                                name = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                            except OSError:
                                continue
                            if "workbuddy" not in name.lower():
                                continue
                            for field in ("InstallLocation", "UninstallString"):
                                try:
                                    val = str(winreg.QueryValueEx(sk, field)[0])
                                except OSError:
                                    continue
                                val = val.strip()
                                if field == "InstallLocation":
                                    val = val.strip('"')
                                else:
                                    # UninstallString 形如 "X:\dir\Uninstall WorkBuddy.exe" /currentuser
                                    # 取第一个引号内的路径；无引号则取到第一个空格/参数前
                                    if val.startswith('"'):
                                        val = val[1:val.find('"', 1)] if '"' in val[1:] else val.strip('"')
                                    else:
                                        val = val.split(" /")[0].split(" -")[0]
                                    val = val.strip()
                                if not val or not os.path.isdir(val) and not os.path.isfile(val):
                                    continue
                                if os.path.isfile(val):
                                    val = os.path.dirname(val)
                                low = val.lower()
                                if low.endswith(("\\bin", "\\resources", "\\versions")):
                                    val = os.path.dirname(val)
                                if val and os.path.isdir(val):
                                    roots.append(val)
                    except OSError:
                        pass
        except OSError:
            pass
    return roots


def candidate_roots():
    cands = list(dict.fromkeys(_registry_roots() + [
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\workbuddy"),
        os.path.expandvars(r"%LOCALAPPDATA%\workbuddy"),
        os.path.expandvars(r"%PROGRAMFILES%\workbuddy"),
        os.path.expandvars(r"%PROGRAMFILES(X86)%\workbuddy"),
        os.path.expandvars(r"%ProgramData%\workbuddy"),
    ]))
    # 注册表给的可能是版本目录本身，向上找含 versions 的根
    fixed = []
    for c in cands:
        c = c.rstrip("\\/")
        if os.path.isdir(os.path.join(c, "versions")):
            fixed.append(c)
        elif os.path.basename(c).lower().startswith(("bin", "resources")) and os.path.isdir(os.path.join(os.path.dirname(c), "versions")):
            fixed.append(os.path.dirname(c))
    return list(dict.fromkeys(fixed))


def find_best_verdir():
    """在所有候选根里找语义版本最新的版本目录"""
    best = None
    for root in candidate_roots():
        for name, d in list_versions(root):
            if best is None or _semver_key(name) > _semver_key(best[0]):
                best = (name, d)
    return best


def refresh_ctx(verdir=None):
    if verdir:
        CTX["ver"] = verdir
    else:
        best = find_best_verdir()
        CTX["ver"] = best[1] if best else None
    CTX["root"] = os.path.dirname(CTX["ver"]) if CTX["ver"] else None
    CTX["asar"] = os.path.join(CTX["ver"], "resources", "app.asar") if CTX["ver"] else None
    CTX["exe"] = os.path.join(CTX["ver"], "WorkBuddy-app.exe") if CTX["ver"] else None
    return CTX["ver"]


# ---------------- 核心 asar / exe 操作 ----------------
def running():
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {PROC}"],
                             capture_output=True, timeout=5).stdout.decode("gbk", "ignore")
        return PROC.lower() in out.lower()
    except Exception:
        return False


def read_asar(path):
    with open(path, "rb") as f:
        head = f.read(16)
        hs = struct.unpack("<I", head[4:8])[0]
        jlen = struct.unpack("<I", head[12:16])[0]
        jbytes = f.read(jlen)
    return jbytes, json.loads(jbytes.decode("utf-8")), hs, 8 + hs


def get_node(hj, path):
    node = hj
    for part in path.strip("/").split("/"):
        node = node["files"][part]
    return node


def integrity_of(blob, bs):
    return {
        "algorithm": "SHA256",
        "hash": hashlib.sha256(blob).hexdigest(),
        "blockSize": bs,
        "blocks": [hashlib.sha256(blob[i:i + bs]).hexdigest()
                   for i in range(0, len(blob), bs)],
    }


def manifest_value_offset(data):
    p = data.find(MANIFEST_MARK)
    if p < 0:
        raise RuntimeError("exe 内嵌完整性清单定位失败（安装布局可能不同）")
    return data.find(b'"value":"', p) + len(b'"value":"')


def patch_status(path, orig, patch):
    """original / patched / missing / broken"""
    jbytes, hj, hs, data_off = read_asar(CTX["asar"])
    node = get_node(hj, path)
    with open(CTX["asar"], "rb") as f:
        f.seek(data_off + int(node["offset"]))
        blob = f.read(node["size"])
    np, no = blob.count(patch), blob.count(orig)
    if np >= 1 and no == 0:
        return "patched"
    if no >= 1 and np == 0:
        return "original"
    if np == 0 and no == 0:
        return "missing"
    return "broken"


def overall_state(selected):
    if not CTX["ver"]:
        return "未找到 WorkBuddy 安装目录 —— 请点【重新定位目录】", "err", []
    lines = [f"版本目录: {CTX['ver']}"]
    states = []
    for key in selected:
        path, orig, patch, desc = PATCHES[key]
        st = patch_status(path, orig, patch)
        states.append(st)
        cn = {"patched": "已生效", "original": "未应用", "missing": "该版本无此目标串", "broken": "状态异常"}[st]
        lines.append(f"{key} {desc}: {cn}")
    try:
        jbytes, hj, hs, data_off = read_asar(CTX["asar"])
        exe_data = open(CTX["exe"], "rb").read()
        vp = manifest_value_offset(exe_data)
        synced = exe_data[vp:vp + 64].decode("ascii") == hashlib.sha256(jbytes).hexdigest()
        lines.append(f"exe/asar 哈希同步: {'是' if synced else '否（会导致闪退）'}")
        if not synced:
            lines.append("提示: 点【打补丁】或【全部还原原版】可恢复同步")
    except Exception as e:
        lines.append(f"exe/asar 哈希检查失败: {e}")
    lines.append(f"WorkBuddy 进程: {'运行中' if running() else '未运行'}")
    bak_ok = (os.path.exists(CTX["asar"] + ".orig-backup")
              and os.path.exists(CTX["exe"] + ".orig-backup"))
    lines.append(f"备份: {'齐全' if bak_ok else '不完整'}")
    if not states:
        return "未勾选任何补丁项", "warn", lines
    if all(s == "patched" for s in states):
        return "所选补丁已全部生效", "ok", lines
    if all(s == "original" for s in states):
        return "所选补丁均未应用（原版行为）", "warn", lines
    if all(s == "missing" for s in states):
        return "所选补丁在该版本均无目标串（版本不匹配）", "err", lines
    return "部分生效 / 状态混杂", "warn", lines


def do_apply(selected):
    asar, exe = CTX["asar"], CTX["exe"]
    bak_asar, bak_exe = asar + ".orig-backup", exe + ".orig-backup"
    if not os.path.exists(bak_asar):
        shutil.copy2(asar, bak_asar)
        log_q.put(("log", "已备份 app.asar"))
    if not os.path.exists(bak_exe):
        shutil.copy2(exe, bak_exe)
        log_q.put(("log", "已备份 WorkBuddy-app.exe"))

    jbytes, hj, hs, data_off = read_asar(asar)
    changed = False
    for key in selected:
        path, orig, patch, desc = PATCHES[key]
        node = get_node(hj, path)
        with open(asar, "rb") as f:
            f.seek(data_off + int(node["offset"]))
            blob = f.read(node["size"])
        if blob.count(patch) >= 1 and blob.count(orig) == 0:
            log_q.put(("log", f"{key} 已生效，跳过"))
            continue
        if blob.count(orig) != 1:
            log_q.put(("err", f"{key} 目标串不存在或不唯一（{blob.count(orig)} 处），跳过 —— 可能是其它版本"))
            continue
        if len(orig) != len(patch):
            log_q.put(("err", f"{key} 等长校验失败，跳过"))
            continue
        new_blob = blob.replace(orig, patch)
        node["integrity"] = integrity_of(new_blob, node["integrity"]["blockSize"])
        with open(asar, "r+b") as f:
            f.seek(data_off + int(node["offset"]))
            f.write(new_blob)
        changed = True
        log_q.put(("log", f"{key} 内容已写入"))

    if not changed:
        log_q.put(("log", "没有新变更。"))
        return

    new_json = json.dumps(hj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(new_json) != len(jbytes):
        log_q.put(("err", "头 JSON 长度变化，中止。请点【全部还原原版】。"))
        return
    with open(asar, "r+b") as f:
        f.seek(16)
        f.write(new_json)

    exe_data = bytearray(open(exe, "rb").read())
    vp = manifest_value_offset(exe_data)
    exe_data[vp:vp + 64] = hashlib.sha256(new_json).hexdigest().encode("ascii")
    with open(exe, "wb") as f:
        f.write(exe_data)
    log_q.put(("ok", "补丁写入完成（integrity + exe 哈希已同步）。"))


def do_revert():
    ok = True
    for bak, dst, name in ((CTX["asar"] + ".orig-backup", CTX["asar"], "app.asar"),
                           (CTX["exe"] + ".orig-backup", CTX["exe"], "WorkBuddy-app.exe")):
        if not os.path.exists(bak):
            log_q.put(("err", f"缺少备份：{os.path.basename(bak)}"))
            ok = False
            continue
        shutil.copy2(bak, dst)
        log_q.put(("log", f"已还原 {name}"))
    if ok:
        log_q.put(("ok", "还原完成（全部补丁一并还原），可正常双击原图标启动。"))


def do_launch():
    if running():
        log_q.put(("log", "WorkBuddy 已在运行，如需重开请先【结束进程】。"))
        return
    subprocess.Popen([CTX["exe"]], cwd=CTX["ver"], creationflags=subprocess.DETACHED_PROCESS)
    log_q.put(("ok", "已启动 WorkBuddy。"))


def task(kind, selected=()):
    try:
        if not CTX["ver"] and kind in ("apply", "revert", "launch", "status"):
            if kind == "status":
                log_q.put(("state", ("未找到 WorkBuddy 安装目录 —— 请点【重新定位目录】", "err")))
                return
            log_q.put(("err", "未找到 WorkBuddy 安装目录，请先【重新定位目录】。"))
            return
        if kind == "status":
            label, tone, lines = overall_state(selected)
            log_q.put(("state", (label, tone)))
            for ln in lines:
                log_q.put(("log", ln))
        elif kind == "apply":
            if running():
                log_q.put(("err", "请先完全退出 WorkBuddy 再打补丁。"))
                return
            if not selected:
                log_q.put(("err", "请至少勾选一个补丁项。"))
                return
            do_apply(selected)
        elif kind == "revert":
            if running():
                log_q.put(("err", "请先完全退出 WorkBuddy 再还原。"))
                return
            do_revert()
        elif kind == "launch":
            do_launch()
        elif kind == "kill":
            subprocess.run(["taskkill", "/F", "/IM", PROC], capture_output=True)
            log_q.put(("log", "已结束 WorkBuddy 进程。"))
    except PermissionError:
        log_q.put(("err", "权限不足（WorkBuddy 装在 Program Files 时需要管理员权限）。"
                          "请右键本工具 → 以管理员身份运行。"))
    except Exception as e:
        log_q.put(("err", f"{type(e).__name__}: {e}"))


# ---------------- GUI ----------------
def build():
    root = tk.Tk()
    root.title("WorkBuddy 截图行为补丁工具")
    root.geometry("760x600")
    root.resizable(False, False)

    frm = ttk.Frame(root, padding=14)
    frm.pack(fill="both", expand=True)
    ttk.Label(frm, text="WorkBuddy 截图行为补丁", font=("Microsoft YaHei", 15, "bold")).pack(anchor="w")

    path_var = tk.StringVar(value="正在探测安装目录…")
    path_lbl = ttk.Label(frm, textvariable=path_var, font=("Microsoft YaHei", 9), foreground="#555")
    path_lbl.pack(anchor="w", pady=(2, 4))

    def update_path_label():
        if CTX["ver"]:
            path_var.set(f"版本目录: {CTX['ver']}")
            path_lbl.configure(foreground="#0a7d28")
        else:
            path_var.set("未找到 WorkBuddy 安装目录 —— 请点【重新定位目录】手动选择")
            path_lbl.configure(foreground="#c02020")

    def pick_dir():
        init = CTX["root"] or CTX["ver"] or os.path.expanduser("~")
        d = filedialog.askdirectory(title="选择 WorkBuddy 安装根目录（含 versions 文件夹）或版本目录",
                                    initialdir=init)
        if not d:
            return
        d = d.rstrip("\\/")
        if _valid_verdir(d):
            ver = d
        else:
            vers = list_versions(d)
            if not vers:
                messagebox.showerror("目录无效", "所选目录下没找到 versions\\<版本>\\WorkBuddy-app.exe 结构。")
                return
            ver = vers[0][1]
        refresh_ctx(ver)
        update_path_label()
        threading.Thread(target=task, args=("status", selected_keys()), daemon=True).start()

    sel_frame = ttk.LabelFrame(frm, text="选择要启用的补丁项", padding=(10, 6))
    sel_frame.pack(fill="x")
    vars_ = {}
    for key in ("P1", "P2"):
        _, _, _, desc = PATCHES[key]
        v = tk.BooleanVar(value=True)
        vars_[key] = v
        ttk.Checkbutton(sel_frame, text=f"{key}  {desc}", variable=v).pack(anchor="w")

    state_var = tk.StringVar(value="检测中…")
    state_lbl = tk.Label(frm, textvariable=state_var, font=("Microsoft YaHei", 12, "bold"),
                         bg="#eee", fg="#333", anchor="w", padx=12, pady=10, relief="groove")
    state_lbl.pack(fill="x", pady=(10, 0))

    row1 = ttk.Frame(frm); row1.pack(fill="x", pady=(12, 4))
    b_apply = ttk.Button(row1, text="打补丁（勾选项）", width=20)
    b_revert = ttk.Button(row1, text="全部还原原版", width=16)
    b_verify = ttk.Button(row1, text="刷新状态", width=12)
    b_kill = ttk.Button(row1, text="结束进程", width=12)
    b_pick = ttk.Button(row1, text="重新定位目录", width=14)
    for b in (b_apply, b_revert, b_verify, b_kill, b_pick):
        b.pack(side="left", padx=(0, 6))

    row2 = ttk.Frame(frm); row2.pack(fill="x", pady=(4, 10))
    b_launch = ttk.Button(row2, text="▶  启动 WorkBuddy（补丁版请用此按钮）", width=36)
    b_launch.pack(side="left")

    ttk.Label(frm, text="操作日志：", font=("Microsoft YaHei", 10)).pack(anchor="w")
    log = scrolledtext.ScrolledText(frm, height=8, font=("Consolas", 10), wrap="word")
    log.pack(fill="both", expand=True)
    log.configure(state="disabled")

    ttk.Label(frm,
              text="说明：打补丁/还原前请先退出 WorkBuddy。补丁后必须用【启动】按钮打开\n"
                   "（双击桌面图标会因启动器验签而闪退）。截图仍进剪贴板，Ctrl+V 手动粘贴。\n"
                   "补丁目标串对应 5.12.3；其它版本若代码不同会提示「该版本无此目标串」并跳过。",
              font=("Microsoft YaHei", 9), foreground="#888", justify="left").pack(anchor="w", pady=(8, 0))

    colors = {"ok": "#0a7d28", "warn": "#b06000", "err": "#c02020"}

    def pump():
        while not log_q.empty():
            kind, payload = log_q.get()
            if kind == "state":
                text, tone = payload
                state_var.set(text)
                state_lbl.configure(bg=colors.get(tone, "#eee"),
                                    fg="white" if tone in colors else "#333")
            else:
                log.configure(state="normal")
                prefix = {"log": "  ", "ok": "[OK] ", "err": "[!!] "}.get(kind, "  ")
                log.insert("end", prefix + str(payload) + "\n", kind)
                log.see("end")
                log.configure(state="disabled")
        root.after(120, pump)

    def selected_keys():
        return [k for k, v in vars_.items() if v.get()]

    def run(kind):
        log.configure(state="normal")
        log.insert("end", f"—— {kind} ——\n")
        log.configure(state="disabled")
        threading.Thread(target=task, args=(kind, selected_keys()), daemon=True).start()
        root.after(800, lambda: threading.Thread(target=task, args=("status", selected_keys()), daemon=True).start())

    b_apply.configure(command=lambda: run("apply"))
    b_revert.configure(command=lambda: (messagebox.askyesno("确认", "确定还原为原版吗？（所有补丁一并还原）") and run("revert")))
    b_verify.configure(command=lambda: run("status"))
    b_kill.configure(command=lambda: run("kill"))
    b_pick.configure(command=pick_dir)
    b_launch.configure(command=lambda: run("launch"))

    for tag, c in (("ok", colors["ok"]), ("err", colors["err"])):
        log.tag_configure(tag, foreground=c)
    pump()
    threading.Thread(target=task, args=("status", selected_keys()), daemon=True).start()
    root.mainloop()


if __name__ == "__main__":
    refresh_ctx()
    build()
