"""通知：email（SMTP）/ 钉钉（群机器人）——二选一（单选，无多选）。
每个通道支持 env 透传 或 系统内设置；env 已配置则 env 优先，系统内设置由前端灰显。
发送失败绝不阻塞业务：只记日志。"""
import base64
import hashlib
import hmac
import os
import time
import urllib.parse
from datetime import datetime

import httpx


def env_info() -> dict:
    """env 透传探测（前端据此灰显系统内设置）"""
    email_env = bool(os.environ.get("NOTIFY_EMAIL_HOST") and os.environ.get("NOTIFY_EMAIL_TO"))
    ding_env = bool(os.environ.get("NOTIFY_DINGTALK_WEBHOOK"))
    ch = (os.environ.get("NOTIFY_CHANNEL") or "").strip().lower()
    if ch not in ("email", "dingtalk"):
        ch = "email" if email_env else ("dingtalk" if ding_env else "none")
    mode = (os.environ.get("NOTIFY_MODE") or "").strip()
    lang = (os.environ.get("NOTIFY_LANG") or "").strip()
    return {"channel": ch, "email": email_env, "dingtalk": ding_env,
            "mode": mode if mode in ("fail_only", "always") else None,
            "notify_lang": lang if lang in ("zh-CN", "en-US") else None}


def _email_cfg(cfg: dict, secrets) -> dict:
    """email 生效配置：env 透传优先，其次系统内设置（密码经 secrets）"""
    if env_info()["email"]:
        return {
            "host": os.environ.get("NOTIFY_EMAIL_HOST"),
            "port": int(os.environ.get("NOTIFY_EMAIL_PORT") or 465),
            "user": os.environ.get("NOTIFY_EMAIL_USER") or "",
            "password": os.environ.get("NOTIFY_EMAIL_PASSWORD") or "",
            "from": os.environ.get("NOTIFY_EMAIL_FROM") or "",
            "to": os.environ.get("NOTIFY_EMAIL_TO") or "",
            "ssl": (os.environ.get("NOTIFY_EMAIL_SSL") or "1") not in ("0", "false"),
        }
    e = dict(cfg.get("email") or {})
    ref = e.pop("password_ref", None)
    e["password"] = secrets.get(ref) if ref else (e.get("password") or "")
    return e


def _ding_cfg(cfg: dict) -> dict:
    if env_info()["dingtalk"]:
        return {"webhook": (os.environ.get("NOTIFY_DINGTALK_WEBHOOK") or "").strip(),
                "secret": (os.environ.get("NOTIFY_DINGTALK_SECRET") or "").strip()}
    d = dict(cfg.get("dingtalk") or {})
    return d


def _send_email(e: dict, subject: str, text: str, is_html: bool = False) -> None:
    import smtplib
    from email.mime.text import MIMEText
    host, port = e.get("host"), int(e.get("port") or 465)
    if not host or not e.get("to"):
        raise RuntimeError("email 缺少 host/to")
    msg = MIMEText(text, "html" if is_html else "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = e.get("from") or e.get("user") or ""
    msg["To"] = e["to"]
    smtp = smtplib.SMTP_SSL(host, port, timeout=20) if (e.get("ssl", True) or port == 465) \
        else smtplib.SMTP(host, port, timeout=20)
    try:
        if not e.get("ssl", True) and port != 465:
            smtp.starttls()
        if e.get("user"):
            smtp.login(e["user"], e.get("password") or "")
        smtp.sendmail(msg["From"], [x.strip() for x in e["to"].split(",") if x.strip()], msg.as_string())
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


def _send_dingtalk(d: dict, title: str, text: str) -> None:
    url = d.get("webhook") or ""
    if not url:
        raise RuntimeError("钉钉缺少 webhook")
    secret = (d.get("secret") or "").strip()
    if secret:
        ts = str(int(time.time() * 1000))
        sign = base64.b64encode(
            hmac.new(secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest()).decode()
        # encodeURIComponent 语义：base64 的 '=' 填充也必须编码（漏编码 -> errcode310000 签名不匹配）
        url = f"{url}&timestamp={ts}&sign={urllib.parse.quote(sign, safe='')}"
    # 官方上限约2万字节（钉钉按UTF-16计量，混合内容不可精确折算）-> 按18000 UTF-8字节保守截断
    _MAXB = 18000
    if len(text.encode("utf-8")) > _MAXB:
        cut = text.encode("utf-8")[:_MAXB - 160].decode("utf-8", errors="ignore")
        from . import i18n as _i
        _d = _i["STRINGS"]["zh" if str(lang).lower().startswith("zh") else "en"]
        text = cut.rstrip() + "\n\n" + _d["rpt.cut"]
    payload = {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
    r = httpx.post(url, json=payload, timeout=15)
    if r.status_code >= 400:
        raise RuntimeError(f"钉钉 HTTP {r.status_code}: {r.text[:160]}")
    body = r.json() if "json" in (r.headers.get("content-type") or "") else {}
    if isinstance(body, dict) and body.get("errcode"):
        raise RuntimeError(f"钉钉 errcode={body.get('errcode')}: {body.get('errmsg')}")


def env_fields() -> dict:
    """逐字段 env 值（供前端“有 env 就显示 env 值并灰显”）；密码/密钥只回 set 标记不回明文"""
    ssl = os.environ.get("NOTIFY_EMAIL_SSL")
    return {
        "email": {
            "host": os.environ.get("NOTIFY_EMAIL_HOST") or "",
            "port": os.environ.get("NOTIFY_EMAIL_PORT") or "",
            "user": os.environ.get("NOTIFY_EMAIL_USER") or "",
            "from": os.environ.get("NOTIFY_EMAIL_FROM") or "",
            "to": os.environ.get("NOTIFY_EMAIL_TO") or "",
            "ssl": ssl if ssl is not None else None,
            "password_set": bool(os.environ.get("NOTIFY_EMAIL_PASSWORD")),
        },
        "dingtalk": {
            "webhook": os.environ.get("NOTIFY_DINGTALK_WEBHOOK") or "",
            "secret_set": bool(os.environ.get("NOTIFY_DINGTALK_SECRET")),
        },
        "notify_lang": (os.environ.get("NOTIFY_LANG") or "").strip(),
    }


def send(cfg: dict, secrets, subject: str, text: str, html: str | None = None) -> None:
    """按（env 优先的）通道配置发送；channel=none 直接返回。
    email 优先用 html 全文（计划页完整报告），dingtalk 用 markdown 文本"""
    env = env_info()
    ch = env["channel"] if env["channel"] not in (None, "", "none") else (cfg.get("channel") or "none")
    if ch == "email":
        _send_email(_email_cfg(cfg, secrets), subject, html or text, is_html=bool(html))
    elif ch == "dingtalk":
        _send_dingtalk(_ding_cfg(cfg), subject, text)


def _fmt_dur(sec) -> str:
    sec = max(0, int(round(float(sec or 0))))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m}m" if m else f"{h}h"
    d, h = divmod(h, 24)
    return f"{d}d{h}h" if h else f"{d}d"


def _esc(x) -> str:
    return (str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _run_report(rec: dict, lang: str = "zh-CN") -> tuple[str, str]:
    """计划页完整信息 -> (markdown文本, HTML全文)：概览 + 逐任务行（状态色标/类型标签/源前缀/明细）"""
    from . import i18n
    d = i18n.STRINGS["zh" if str(lang).lower().startswith("zh") else "en"]
    ok, fail, skip = rec.get("ok"), rec.get("fail"), rec.get("skip")
    head = d["rpt.summary"].format(a=ok, b=fail, c=skip, d=_fmt_dur(rec.get("duration_s")))
    if rec.get("label"):
        head = f"{rec['label']} · {head}"   # 单组备份：报告首行标明是哪一组
    if rec.get("canceled"):
        head += " ·" + d["rpt.canceled"]
        if rec.get("not_run"):
            head += " ·" + d["rpt.notrun"].format(n=rec["not_run"])
    _parts = []
    pr = rec.get("pruned") or {}
    if (pr.get("removed") or 0) > 0:
        _parts.append(d["rpt.pruned"].format(n=pr["removed"]))
    if rec.get("mirror_pruned"):
        _parts.append(d["rpt.mpruned"].format(n=rec["mirror_pruned"]))
    extra = (" · " + " · ".join(_parts)) if _parts else ""
    TYPE = {"compose": ("compose", "#2f7fe0"), "volume": ("volume", "#06b6d4"),
            "folder": ("folder", "#64748b"), "dump": ("db", "#a78bfa")}
    rows, buckets = [], {"fail": [], "ok": [], "skip": []}
    for r in rec.get("results") or []:
        st = r.get("status")
        uptodate = st == "skip" and (r.get("up_to_date") or "远端存档仍在" in str(r.get("error") or ""))
        if st == "ok" or uptodate:
            mark, color = "✓", "#16a34a"
        elif st == "fail":
            mark, color = "✗", "#dc2626"
        else:
            mark, color = "○", "#d97706"
        tm = TYPE.get(r.get("type"))
        tag = (f'<span style="padding:1px6px;border-radius:6px;font-size:11px;'
               f'color:{tm[1]};background:{tm[1]}2e">{tm[0]}</span>') if tm else ""
        node = f'{r.get("node")} / ' if r.get("node") else ""
        detail = str(r.get("error") or r.get("note") or r.get("file") or "")
        if r.get("code"):
            _k = ("res." + r["code"])
            if _k in d:
                detail = d[_k].format(**(r.get("args") or {}))
        rows.append(f'<tr><td style="color:{color};font-weight:700;padding-right:6px;white-space:nowrap">{mark}</td>'
                    f'<td style="padding-right:6px;white-space:nowrap">{tag}</td>'
                    f'<td style="font-family:ui-monospace,Menlo,monospace;white-space:nowrap">{_esc(node)}<b>{_esc(r.get("task"))}</b></td>'
                    f'<td style="color:#555;font-size:12px">{_esc(detail[:220]) if st == "fail" else ""}</td></tr>')
        # ---- 钉钉 md（官方子集：无颜色/无内联样式 -> emoji 代色、反引号防下划线被解析成斜体）----
        # 与网页语义一致：成功=✅、健康跳过（远端存档仍在）=♻️、非健康跳过=🟡、失败=❌
        if st == "fail":
            emoji = "❌"
        elif uptodate:
            emoji = "♻️"
        elif st == "ok":
            emoji = "✅"
        else:
            emoji = "🟡"
        ttag = f"**[{tm[0]}]** " if tm else ""
        line = f"{emoji} {ttag}`{node}{r.get('task')}`"
        # 推送保持简要：图标已表意（♻️=健康跳过 🟡=待关注 ❌=失败），仅失败行附原因
        if detail and st == "fail":
            line += f" — `{detail[:160]}`"
        buckets["fail" if st == "fail" else ("skip" if st == "skip" else "ok")].append(line)
    html_doc = ('<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif">'
                '<h3 style="margin:0 0 4px;font-size:16px">DockerKeeper 备份报告</h3>'
                f'<div style="color:#444;font-size:13px">{_esc(rec.get("at"))} · <b>{_esc(head)}</b>{_esc(extra)}</div>'
                '<table style="border-collapse:collapse;margin-top:8px;width:100%;font-size:13px">'
                + "".join(rows) + "</table></div>")
    md = [f"### {d['rpt.title']}",
          f"**{_esc(rec.get('at'))}** · {head}"]
    if extra.strip(" ·"):
        md.append(f"> {extra.strip(' ·')}")
    for key, tkey in (("fail", "rpt.gfail"), ("ok", "rpt.gok"), ("skip", "rpt.gskip")):
        title = d[tkey]
        lines = buckets[key]
        if not lines:
            continue
        md.append("")
        md.append("**" + title.format(n=len(lines)) + "**")
        md.extend(f"{i}. {ln}" for i, ln in enumerate(lines, 1))
    md_text = "\n".join(md)
    return md_text, html_doc


def send_run(store, secrets, rec: dict) -> None:
    """执行完成后的自动通知（全量 / 单组手动备份 / 手动终止；失败优先策略）"""
    try:
        cfg = store.get_notify() or {}
        env = env_info()
        # env 优先（邮件/钉钉双设时 env_info 已按邮件优先裁决），系统内仅作无 env 时的兜底
        ch = env["channel"] if env["channel"] not in (None, "", "none") else (cfg.get("channel") or "none")
        if ch in (None, "", "none"):
            return
        mode = env.get("mode") or cfg.get("mode") or "fail_only"
        fails = [r for r in (rec.get("results") or []) if r.get("status") == "fail"]
        if mode == "fail_only" and not fails and not rec.get("canceled"):
            return
        # 计划页完整信息：概览 + 全部任务行（非只列失败）
        lang = env.get("notify_lang") or cfg.get("notify_lang") or cfg.get("lang") or "en-US"
        from . import i18n as _i18n
        _d = _i18n.STRINGS["zh" if str(lang).lower().startswith("zh") else "en"]
        subject = _d["rpt.subject"].format(a=rec.get("ok"), b=rec.get("fail"), c=rec.get("skip"))
        if rec.get("label"):
            subject = f"{rec['label']} · {subject}"   # 单组备份：标明是哪一组
        md, html_doc = _run_report(rec, lang)
        send(cfg, secrets, subject, md, html=html_doc)
    except Exception as e:
        from . import logs
        logs.log("error", "sys", f"通知发送失败: {e}", code="notify_fail", args={"e": str(e)[:200]})
        return
    from . import logs
    logs.log("info", "sys", f"通知已发送（通道 {ch}）", code="notify_sent", args={"ch": ch})
