"""HTTP API：/easy_cn_prompt/*（见开发文档 §8）。"""

from __future__ import annotations

import re
import time

from aiohttp import web

from ..lexicon.db import CATEGORY_META, get_lexicon
from ..lexicon.db import _has_cjk
from ..nodes.cn_prompt_node import parse_chunks, parse_weight_syntax

ROUTES = web.RouteTableDef()


@ROUTES.get("/easy_cn_prompt/status")
async def status(request: web.Request) -> web.Response:
    lex = get_lexicon()
    from ..lexicon import custom_dict

    return web.json_response({
        "ok": True,
        "lexicon": lex.stats(),
        "custom_count": custom_dict.count(),
        "categories": {str(k): v for k, v in CATEGORY_META.items()},
        "translate_backends": [],  # 二期填充，前端据此动态渲染
        "version": "0.26.2-demo",
    })


@ROUTES.get("/easy_cn_prompt/search")
async def search(request: web.Request) -> web.Response:
    q = request.query.get("q", "")
    try:
        limit = max(1, min(100, int(request.query.get("limit", 30))))
    except ValueError:
        limit = 30

    t0 = time.perf_counter()
    results = get_lexicon().search(q, limit=limit)
    elapsed = (time.perf_counter() - t0) * 1000.0

    return web.json_response({
        "query": q,
        "elapsed_ms": round(elapsed, 2),
        "results": results,
    })


@ROUTES.get("/easy_cn_prompt/lookup")
async def lookup(request: web.Request) -> web.Response:
    lex = get_lexicon()
    en = request.query.get("en")
    cn = request.query.get("cn")

    if en:
        item = lex.lookup_en(en)
        return web.json_response({"results": [item] if item else []})
    if cn:
        return web.json_response({"results": lex.lookup_cn(cn)})
    return web.json_response({"results": []})


@ROUTES.post("/easy_cn_prompt/lookup/batch")
async def lookup_batch(request: web.Request) -> web.Response:
    """批量把英文标签查成中文名（查不到的不返回）。

    请求：{"items": ["long hair", "twintails", ...]}
    返回：{"ok": true, "map": {"long hair": "长发", ...}}

    用途：角色大图下方要显示特征词的中文名。
    词库里没有的**不编造**，直接不返回，前端原样显示英文。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)

    items = body.get("items") or []
    if not isinstance(items, list):
        return web.json_response({"ok": False, "error": "items 必须是数组"}, status=400)

    lex = get_lexicon()
    out: dict[str, str] = {}
    for raw in items[:200]:
        key = str(raw or "").strip()
        if not key or key in out:
            continue
        try:
            hit = lex.lookup_en(key)
        except Exception:  # noqa: BLE001
            hit = None
        if not hit:
            continue
        cn = (hit.get("cn") or "").strip()
        if cn:
            out[key] = cn
    return web.json_response({"ok": True, "map": out})


@ROUTES.get("/easy_cn_prompt/categories")
async def categories(request: web.Request) -> web.Response:
    return web.json_response({str(k): v for k, v in CATEGORY_META.items()})


def _split_segments(text: str) -> list[str]:
    """按中英文逗号 / 换行 / 分号拆段，并丢掉空段。"""
    import re

    parts = re.split(r"[,，;；\n]+", text or "")
    return [p.strip() for p in parts if p.strip()]


@ROUTES.post("/easy_cn_prompt/convert")
async def convert(request: web.Request) -> web.Response:
    """把一段普通提示词批量解析成词块。

    请求：{"text": "1girl, 长发, smile", "allow_unlisted": true}
    返回：{"items": [{"raw","matched","en","cn","category","source","unlisted"}...]}

    匹配优先级：英文精确 → 中文精确 → 中文子串最佳一条 → 未收录
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)

    text = body.get("text", "")
    allow_unlisted = bool(body.get("allow_unlisted", True))
    base_model = body.get("base_model", "")
    anima = "anima" in str(base_model).lower()
    lex = get_lexicon()

    items: list[dict] = []
    for seg in _split_segments(text):
        # 先剥离 A1111 权重语法：`(tag:1.2)` -> ("tag", 1.2)
        bare, weight = parse_weight_syntax(seg)
        if not bare:
            continue

        hit = lex.lookup_en(bare)
        if hit is None:
            cn_hits = lex.lookup_cn(bare)
            hit = cn_hits[0] if cn_hits else None
        if hit is None and _has_cjk(bare):
            # 中文整句：退而求其次，用搜索的第一条
            sub = lex.search(bare, limit=1)
            hit = sub[0] if sub else None

        if hit is not None:
            cat = hit.get("category", 0)
            items.append({
                "raw": seg,
                "matched": True,
                "en": hit["en"],
                # Anima 基础模型：画师标签加 @ 前缀（词块里存的就是带回的显示值）
                "display_en": ("@" + hit["en"]) if (anima and cat == 1 and not hit["en"].startswith("@")) else hit["en"],
                "cn": hit["cn"] if hit.get("has_cn") else "",
                "category": cat,
                "source": hit.get("source", "builtin"),
                "unlisted": False,
                "weight": weight,
            })
        elif allow_unlisted:
            items.append({
                "raw": seg,
                "matched": False,
                "en": bare,
                "display_en": bare,
                "cn": bare,
                # 未收录 → 待确认(21)，供前端「分类待确认」按钮批量处理
                "category": 21,
                # 未收录词不在自定义词库里，别标成 custom
                "source": "builtin",
                "unlisted": True,
                "weight": weight,
            })

    return web.json_response({
        "ok": True,
        "items": items,
        "total": len(items),
        "matched": sum(1 for i in items if i["matched"]),
    })


# ---------------- 自定义词库（一期：保存 / 列表 / 删除） ----------------

@ROUTES.post("/easy_cn_prompt/custom/save")
async def custom_save(request: web.Request) -> web.Response:
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)

    res = custom_dict.save(
        en=body.get("en", ""),
        cn=body.get("cn", ""),
        category=body.get("category", 0),
        note=body.get("note", ""),
        # 前端「保存到词库」子菜单可指定目标词库（id 或名称）
        dict_id=int(body.get("dict_id") or 0),
        dict_name=body.get("dict_name", "") or "",
    )
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.get("/easy_cn_prompt/custom/list")
async def custom_list(request: web.Request) -> web.Response:
    from ..lexicon import custom_dict

    return web.json_response({"results": custom_dict.list_all()})


@ROUTES.post("/easy_cn_prompt/custom/delete")
async def custom_delete(request: web.Request) -> web.Response:
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)

    res = custom_dict.delete(en=body.get("en", ""), cn=body.get("cn", ""))
    return web.json_response(res, status=200 if res.get("ok") else 400)


# ---------------- 翻译（Hy-MT2） ----------------

@ROUTES.get("/easy_cn_prompt/translate/models")
async def translate_models(request: web.Request) -> web.Response:
    """列出可用的翻译模型（扫描 models/easy_cn_prompt/*.gguf）。"""
    from ..translate import base as tb

    models = tb.list_models()
    return web.json_response({
        "ok": True,
        "models": models,
        "dir": tb.models_dir(),
        # 一个都没有时前端给出下载提示
        "hint": ("把 Hy-MT2 的 gguf 放进上面这个目录即可，例如 "
                 "Hy-MT2-1.8B-Q4_K_M.gguf（约 1.1GB）"),
    })


@ROUTES.post("/easy_cn_prompt/translate")
async def translate(request: web.Request) -> web.Response:
    """批量翻译未收录词块。

    方向**按内容自动判定**（不再由调用方指定）：
      - 含中文  → 译成英文（最终输出必须是英文标签）
      - 纯英文  → 译成中文（只用来生成中文显示名，输出仍保留原英文）

    请求：{"items": ["赛博狐狸", "cyber fox"], "model": "xxx.gguf"}
    返回：{"ok": true, "results": [
             {"text", "translation", "direction", "en", "cn", "lexicon_hit"}, ...]}
    """
    import anyio

    from ..translate import base as tb

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)

    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        return web.json_response({"ok": False, "error": "items 不能为空"}, status=400)
    # 显式指定方向的项（True = 强制中译英）
    # 用于"用户改了中文、要求据此重译英文"的场景：此时必须是中译英，
    # 不能按内容自动判定 —— 改的中文里可能含字母（如「A罩杯」），
    # 会被 is_mixed() 判成"中英混合 → 英译中"，方向就反了。
    force_en = body.get("force_en") or []

    model_name = body.get("model", "")
    tr = tb.LlamaGgufTranslator(model_name)
    if not tr.available():
        return web.json_response({
            "ok": False,
            "error": f"找不到翻译模型：{model_name or '(未选择)'}",
            "models_dir": tb.models_dir(),
        }, status=400)

    lex = get_lexicon()
    results: list[dict] = []
    errors: list[str] = []

    for idx, raw in enumerate(items[:200]):
        text = str(raw).strip()
        if not text:
            continue

        # ★ 去掉权重语法再翻译 ★
        # 前端会把权重拼进显示文本（"双马尾 (1.2)"），
        # 那是给人看的，不该送去翻译 —— 否则模型会把 "(1.2)" 也译了。
        text = tb.strip_weight(text) or text

        # 显式指定了方向就用它；否则按内容判定：
        #   中英混合 → 译成中文（取英文部分）
        #   纯中文   → 译成英文
        #   纯英文   → 译成中文
        forced = bool(force_en[idx]) if idx < len(force_en) else False
        to_english = True if forced else tb.detect_direction(text)
        direction = "zh2en" if to_english else "en2zh"

        # ★ 中英混合时，先抽出英文部分作为翻译输入 ★
        # 例："1girl 少女" → 拿 "1girl" 去译，得到 "1girl / 少女"，
        # 而不是把整串当中文句子译成英文。
        if tb.is_mixed(text):
            en_part = " ".join(
                tok for tok in re.split(r"[,\s，、；;]+", text)
                if re.search(r"[A-Za-z]", tok)
            ).strip()
            if en_part:
                text = en_part

        # ★ 第一优先：先查词库 ★
        # 词库里有官方中英对照（如 "双马尾" ↔ twintails），
        # 比模型翻译准得多，也快得多。命中就不必再跑模型。
        #
        # ⚠️ 匹配方式按方向区分：
        #   中文→英文：**精确优先，前缀次之，纯包含不采纳**
        #   英文→中文：**必须完全匹配**
        #
        # 中文侧不能无脑用模糊搜索取第一条 —— 那会把"别人的中文名里
        # 恰好含这两个字"的标签当成命中：
        #   头发 → wavy hair（波浪头发）     ← 实测串味
        #   下巴 → hand_on_own_chin（手托下巴）← 实测串味
        # 这类词词库里本来就没有精确条目，正确做法是**交给模型翻译**。
        if to_english:
            # ★ 翻译只认**完全相等** ★
            # 前缀/包含匹配是给"补全候选"用的，翻译不能采纳 ——
            # 否则"头发"会被换成"头发散开(hair_spread_out)"、
            # "下巴"换成"下巴带(chinstrap)"，全是别的标签。
            # 词库里没有就交给模型翻译，那才是它该干的活。
            hits = lex.lookup_cn(text)
        else:
            one = lex.lookup_en(text)          # ★ 完全匹配
            hits = [one] if one else []

        # ★ 中英混合时，先单独拿英文部分查一次词库 ★
        #
        # 前端送来的是「中文名 英文标签」（如 "杰作 masterpiece"），
        # 含中文 → 会被判定为 zh2en 方向并拿**整串**去查词库 —— 查不到。
        # 但英文部分本身可能就是内置质量词（masterpiece）或已有官方标签，
        # 这类词**根本不需要翻译**，直接查出来返回即可。
        #
        # ⚠️ 必须**先确认整串确实中英混合**才能这么做。
        #    早期版本只判断"第一个英文 token 是否等于整串"，
        #    于是纯英文多词输入（如 "clean teeth"）被误判为混合，
        #    拿第一个词 "clean" 去查 → 命中质量词 → 直接返回 "clean"，
        #    后面的 "teeth" 被丢掉（用户反馈的现象）。
        if tb.is_mixed(text):
            en_only = ""
            for tok in text.replace("，", ",").split():
                tok = tok.strip()
                if tok and not tb.has_cjk(tok):
                    en_only = tok          # 取第一个纯英文 token（即英文标签）
                    break
            if en_only:
                pre = lex.lookup_en(en_only)
                if pre:
                    results.append({
                        "text": text,
                        "translation": pre["en"],
                        "direction": "pre-matched",
                        "en": pre["en"],
                        "cn": pre["cn"] or text,
                        "category": pre.get("category", 5),
                        "lexicon_hit": True,
                        "ok": True,
                    })
                    continue

        if hits:
            found = hits[0]
            results.append({
                "text": text,
                "translation": found["en"],
                "direction": direction,
                "en": found["en"],
                "cn": found["cn"] or text,
                "category": found.get("category", 0),   # ★ 命中词库时带回分类
                "lexicon_hit": True,
                "ok": True,
            })
            continue

        # ★ 第二优先：词库没有，才动模型 ★
        try:
            # 子进程推理会阻塞，丢到线程池，别卡住 aiohttp 事件循环
            out = await anyio.to_thread.run_sync(
                lambda t=text, d=to_english: tb.translate_cached(tr, t, d)
            )
        except Exception as e:  # noqa: BLE001
            errors.append(f"{text}: {e}")
            results.append({
                "text": text, "translation": "", "direction": direction,
                "en": text, "cn": "", "lexicon_hit": False,
                "ok": False, "error": str(e),
            })
            continue

        en, cn = text, ""
        hit = False

        if to_english:
            # 中文 → 英文：译文就是新的英文输出；中文显示名沿用用户原文
            en = out or text
            cn = text
        else:
            # 英文 → 中文：输出仍是原英文；译文作为中文显示名
            cn = out or ""
            # 拿译出来的中文**再查一次**词库，命中就用正式标签覆盖。
            # （例：把 "kitty ears" 译成「猫耳」→ 词库命中 cat_ears）
            #
            # ⚠️ 这里属"英文→中文"路径 → 按需求方要求用**完全匹配**。
            # 若用模糊搜索，译文「猫」会命中「猫耳」等词，曲解原意。
            if cn:
                found = None
                try:
                    more = lex.lookup_cn(cn)      # ★ 完全匹配，不 search 兜底
                    found = more[0] if more else None
                except Exception:  # noqa: BLE001
                    found = None
                if found:
                    en = found["en"]
                    cn = found["cn"] or cn
                    hit = True

        results.append({
            "text": text,
            "translation": out,
            "direction": direction,
            "en": en,
            "cn": cn,
            "lexicon_hit": hit,
            "ok": True,
        })

    return web.json_response({
        "ok": True,
        "results": results,
        "ok_count": sum(1 for r in results if r["ok"]),
        "fail_count": len(errors),
        "errors": errors[:5],
    })


@ROUTES.get("/easy_cn_prompt/translate/status")
async def translate_status(request: web.Request) -> web.Response:
    """翻译子系统状态：模型是否就绪、后端类型。"""
    from ..translate import base as tb

    models = tb.list_models()
    return web.json_response({
        "ok": True,
        "ready": bool(models),
        "model_count": len(models),
        "models_dir": tb.models_dir(),
    })


# ---------------- 词库管理 ----------------

@ROUTES.get("/easy_cn_prompt/dicts")
async def dicts_list(request: web.Request) -> web.Response:
    """列出全部词库（含内置），按顺序排。"""
    from ..lexicon import custom_dict

    return web.json_response({"ok": True, "dicts": custom_dict.list_dicts()})


@ROUTES.post("/easy_cn_prompt/dicts/create")
async def dicts_create(request: web.Request) -> web.Response:
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.create_dict(body.get("name", ""))
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.post("/easy_cn_prompt/dicts/rename")
async def dicts_rename(request: web.Request) -> web.Response:
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.rename_dict(int(body.get("id", -1)), body.get("name", ""))
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.post("/easy_cn_prompt/dicts/toggle")
async def dicts_toggle(request: web.Request) -> web.Response:
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.set_enabled(int(body.get("id", -1)), bool(body.get("enabled", True)))
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.post("/easy_cn_prompt/dicts/reorder")
async def dicts_reorder(request: web.Request) -> web.Response:
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.reorder_dicts(body.get("order") or [])
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.post("/easy_cn_prompt/dicts/delete")
async def dicts_delete(request: web.Request) -> web.Response:
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.delete_dict(int(body.get("id", -1)))
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.get("/easy_cn_prompt/dicts/export")
async def dicts_export(request: web.Request) -> web.Response:
    """导出词库为 JSON 文件下载。"""
    from ..lexicon import custom_dict

    try:
        did = int(request.query.get("id", "1"))
        fmt = (request.query.get("format") or "json").lower()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "参数错误"}, status=400)

    data = custom_dict.export_dict(did)
    if not data.get("ok"):
        return web.json_response(data, status=400)

    if fmt == "csv":
        lines = ["en,cn,category"]
        for t in data["tags"]:
            en = str(t["en"]).replace(",", " ")
            cn = str(t["cn"]).replace(",", " ")
            lines.append(f"{en},{cn},{t.get('category', 0)}")
        body = "\n".join(lines).encode("utf-8")
        ctype = "text/csv"
        ext = "csv"
    else:
        import json as _json

        body = _json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        ctype = "application/json"
        ext = "json"

    safe = "".join(ch for ch in str(data["name"]) if ch not in '\\/:*?"<>|') or "dict"
    # ⚠️ 不要把 charset 写进 content_type —— aiohttp 会直接抛
    # ValueError("charset must not be in content_type argument")。
    # charset 用单独的 charset 参数指定。
    return web.Response(
        body=body,
        content_type=ctype,
        charset="utf-8",
        headers={"Content-Disposition": f'attachment; filename="{safe}.{ext}"'},
    )


@ROUTES.post("/easy_cn_prompt/dicts/import")
async def dicts_import(request: web.Request) -> web.Response:
    """导入词库。

    接受：
      · JSON 正文 {"name": ..., "tags": [...]}（或直接文件内容字符串）
      · CSV 文本
    也支持 multipart 上传（字段名 file）。
    """
    import json as _json

    from ..lexicon import custom_dict

    target_name = ""
    raw_text = ""
    payload = None

    ctype = (request.headers.get("Content-Type") or "").lower()
    if "multipart/form-data" in ctype:
        try:
            post = await request.post()
            f = post.get("file")
            if f is not None:
                raw_text = f.file.read().decode("utf-8", errors="replace")
            target_name = (post.get("name") or "").strip()
        except Exception as e:  # noqa: BLE001
            return web.json_response({"ok": False, "error": f"上传解析失败：{e}"}, status=400)
    else:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            raw_text = (await request.text()) or ""
        else:
            if isinstance(payload, dict):
                target_name = (payload.get("name") or "").strip()
                if "content" in payload:
                    raw_text = str(payload.get("content") or "")
                    payload = None

    if payload is None:
        if not raw_text.strip():
            return web.json_response({"ok": False, "error": "没有收到内容"}, status=400)
        res = custom_dict.import_dict(raw_text, target_name)
    else:
        res = custom_dict.import_dict(payload, target_name)

    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.get("/easy_cn_prompt/dicts/tags")
async def dicts_tags(request: web.Request) -> web.Response:
    """列出某词库（或全部）的词条。"""
    from ..lexicon import custom_dict

    did = request.query.get("id")
    try:
        did_i = int(did) if did not in (None, "", "all") else None
    except Exception:  # noqa: BLE001
        did_i = None
    return web.json_response({"ok": True, "tags": custom_dict.list_all(dict_id=did_i)})


# ---------------- 自动分类（SetFit） ----------------

@ROUTES.get("/easy_cn_prompt/classify/status")
async def classify_status(request: web.Request) -> web.Response:
    """分类器是否可用。"""
    from ..translate import classify

    ok, why = classify.available()
    return web.json_response({"ok": True, "ready": ok, "message": why})


@ROUTES.post("/easy_cn_prompt/classify")
async def classify_tags(request: web.Request) -> web.Response:
    """对一批标签自动分类。

    请求：{"items": ["长发 长发", "水枪 水枪"]}
      —— 每项是「中文名 英文标签」，中文名提供关键语义信息。
    返回：{"ok": true, "results": [{"text","cat","conf"}]}

    只有置信度 ≥ 阈值的才建议采纳（默认 0.6），
    前端按 0.8 直接采纳 / 0.6~0.8 待复核 两档处理。
    """
    import anyio

    from ..translate import classify

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)

    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        return web.json_response({"ok": False, "error": "items 不能为空"}, status=400)

    ok, why = classify.available()
    if not ok:
        return web.json_response({"ok": False, "error": why}, status=400)

    # 子进程推理会阻塞，丢线程池
    res = await anyio.to_thread.run_sync(
        lambda: classify.classify([str(x) for x in items[:200]])
    )
    if not res.get("ok"):
        return web.json_response(res, status=500)
    return web.json_response(res)


@ROUTES.post("/easy_cn_prompt/dicts/set_default")
async def dicts_set_default(request: web.Request) -> web.Response:
    """设置「一键收录」的目标词库。传 id=0 表示取消默认。"""
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    did = body.get("id") or 0
    res = custom_dict.set_default_dict(int(did) if did else None)
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.get("/easy_cn_prompt/dicts/default")
async def dicts_get_default(request: web.Request) -> web.Response:
    """取默认词库（一键收录的目标）。未设置时 dict 为 null。"""
    from ..lexicon import custom_dict

    return web.json_response({"ok": True, "dict": custom_dict.get_default_dict()})


# ---------------- 设置：类型顺序 ----------------

@ROUTES.get("/easy_cn_prompt/settings/category_order")
async def settings_get_order(request: web.Request) -> web.Response:
    """取类型排序（用于「整理词块」）。待确认永远在最后。"""
    from ..lexicon import custom_dict

    return web.json_response({"ok": True, "order": custom_dict.get_category_order()})


@ROUTES.post("/easy_cn_prompt/settings/category_order")
async def settings_set_order(request: web.Request) -> web.Response:
    """保存类型排序。待确认会被强制挪到最后。"""
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.set_category_order(body.get("order") or [])
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.get("/easy_cn_prompt/settings/confidence")
async def settings_get_conf(request: web.Request) -> web.Response:
    """取分类置信度阈值。"""
    from ..lexicon import custom_dict

    return web.json_response({"ok": True, "confidence": custom_dict.get_confidence()})


@ROUTES.post("/easy_cn_prompt/settings/confidence")
async def settings_set_conf(request: web.Request) -> web.Response:
    """设置分类置信度阈值（0.5~0.99）。"""
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.set_confidence(body.get("confidence", custom_dict.CONF_DEFAULT))
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.get("/easy_cn_prompt/settings/escape_parens")
async def settings_get_escape(request: web.Request) -> web.Response:
    """取「括号转义」开关。"""
    from ..lexicon import custom_dict

    return web.json_response({"ok": True,
                              "escape_parens": custom_dict.get_escape_parens()})


@ROUTES.post("/easy_cn_prompt/settings/escape_parens")
async def settings_set_escape(request: web.Request) -> web.Response:
    """设置「括号转义」开关（默认关闭）。"""
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.set_escape_parens(body.get("escape_parens"))
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.get("/easy_cn_prompt/favs/{kind}")
async def favs_list(request: web.Request) -> web.Response:
    """列出本地收藏（kind = characters / artists）。"""
    from ..lexicon import custom_dict

    kind = request.match_info.get("kind", "characters")
    return web.json_response({
        "ok": True,
        "items": custom_dict.list_fav_characters(kind),
    })


@ROUTES.post("/easy_cn_prompt/favs/{kind}/toggle")
async def favs_toggle(request: web.Request) -> web.Response:
    """收藏 / 取消收藏一个角色。

    请求：{"slug","name","copyright","copyright_name","trigger",
           "tags":[...],"thumb_url","img_url","count"}
    返回：{"ok":true,"favorited":true/false}
    """
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    kind = request.match_info.get("kind", "characters")
    body = dict(body or {})
    body["kind"] = kind
    res = custom_dict.toggle_fav_character(body)
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.get("/easy_cn_prompt/settings/common_weights")
async def settings_get_weights(request: web.Request) -> web.Response:
    """取「常用权重」列表。"""
    from ..lexicon import custom_dict

    return web.json_response({"ok": True,
                              "weights": custom_dict.get_common_weights()})


@ROUTES.post("/easy_cn_prompt/settings/common_weights")
async def settings_set_weights(request: web.Request) -> web.Response:
    """设置「常用权重」列表（0~5，去重，最多 12 个）。"""
    from ..lexicon import custom_dict

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)
    res = custom_dict.set_common_weights(body.get("weights"))
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.post("/easy_cn_prompt/builtin/set_category")
async def builtin_set_category(request: web.Request) -> web.Response:
    """直接修改**内置词库**里标签的分类。

    需求方明确要求：改内置词库的词时直接改 tag.sqlite（§12X）。
    写前自动备份。
    """
    from ..lexicon.db import update_builtin_categories

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)

    pairs = body.get("pairs") or []
    if not pairs and body.get("en"):
        pairs = [[body["en"], body.get("category", 0)]]
    res = update_builtin_categories([(p[0], p[1]) for p in pairs if len(p) >= 2])
    return web.json_response(res, status=200 if res.get("ok") else 400)


@ROUTES.post("/easy_cn_prompt/format")
async def format_prompt(request: web.Request) -> web.Response:
    """把编辑器内容格式化成**最终会输出的提示词文本**。

    请求：{"text": "<chunk>..</chunk>,...", "base_model": "Anima"}
    返回：{"ok": true, "text": "1girl, long hair, smile"}

    用途：前端「批量操作 → 复制」需要拿到与节点**完全一致**的输出格式
    （下划线转空格、画师 @ 前缀、权重语法等规则都在 Python 侧）。
    这里直接复用节点的 parse_chunks，保证逐字节一致。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求体不是合法 JSON"}, status=400)

    text = body.get("text", "")
    base_model = body.get("base_model", "") or ""
    sep = body.get("separator", ", ")

    # base_model 非法时退回默认，避免 _rules_for 出问题
    from ..nodes.cn_prompt_node import BASE_MODELS

    if base_model not in BASE_MODELS:
        base_model = BASE_MODELS[0]

    # 括号转义开关与节点执行保持一致（同一份设置）
    from ..lexicon import custom_dict as _cd

    esc = bool(_cd.get_escape_parens())
    try:
        out, _disabled = parse_chunks(text or "", sep, esc, base_model)
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"ok": False, "error": f"格式化失败：{exc}"}, status=400)

    return web.json_response({"ok": True, "text": out})


# ---------------- 角色库（animadex.net 代理） ----------------
#
# 为什么不直接让前端调 animadex：
#   浏览器跨域请求会被 CORS 拦（响应没有 Access-Control-Allow-Origin）。
#   这里由后端转发，顺便做短时缓存，避免用户连续翻页时把上游打爆。

_ANIMADEX = "https://animadex.net"
_CHAR_CACHE: dict[str, tuple[float, dict]] = {}
_CHAR_CACHE_TTL = 300.0   # 5 分钟


async def _animadex_get(path: str, params: dict) -> dict:
    """请求 animadex 的接口（带进程内短时缓存）。"""
    import time as _t

    from aiohttp import ClientSession

    # ★ 必须做 URL 编码 ★
    # 筛选值里含空格（如 hair_color="blue hair"），
    # 直接拼进 URL 会变成非法请求，上游解析失败 → 返回全量结果。
    # 用 urlencode 统一处理（空格会编码成 %20）。
    from urllib.parse import urlencode

    # ★ 同名参数可能多次出现（多选筛选）★
    # urlencode 需要 [(k, v), ...] 才能重复输出同一个键；
    # 若压缩成 dict，后一个值会覆盖前一个 → 多选只有第一个生效。
    pairs: list[tuple[str, str]] = []
    for k, v in params.items():
        if isinstance(v, (list, tuple)):
            for item in v:
                if item not in (None, ""):
                    pairs.append((k, str(item)))
        elif v not in (None, "", []):
            pairs.append((k, str(v)))
    qs = urlencode(pairs)
    url = f"{_ANIMADEX}{path}" + (f"?{qs}" if qs else "")
    now = _t.time()
    hit = _CHAR_CACHE.get(url)
    if hit and now - hit[0] < _CHAR_CACHE_TTL:
        return hit[1]

    async with ClientSession(timeout=__import__("aiohttp").ClientTimeout(total=20)) as sess:
        async with sess.get(url, headers={"User-Agent": "EasyCNPrompt/1.0"}) as r:
            if r.status != 200:
                text = (await r.text())[:200]
                raise RuntimeError(f"上游返回 {r.status}：{text}")
            data = await r.json()

    _CHAR_CACHE[url] = (now, data)
    if len(_CHAR_CACHE) > 60:
        # 简单的容量控制：清掉最早的一半
        for k in sorted(_CHAR_CACHE, key=lambda k: _CHAR_CACHE[k][0])[:30]:
            _CHAR_CACHE.pop(k, None)
    return data


# 这些筛选项支持多选（同名参数可重复出现）
_MULTI_FILTERS = ("copyright", "hair_color", "hair_length", "eye_color",
                  "gender", "category", "score")

# 支持的两类主体：路径前缀 → 上游路径段
_KINDS = {
    "characters": "characters",
    "artists": "artists",
}


def _kind_from_path(path: str, suffix: str) -> str:
    """从 /characters/search 这类路径里取 kind。"""
    head = path.split("/")[0]
    return head if head in _KINDS else "characters"


@ROUTES.get("/easy_cn_prompt/{kind}/search")
async def characters_search(request: web.Request) -> web.Response:
    """搜索角色（转发 animadex）。

    参数：q / sort / page / copyright / hair_color / hair_length
         / eye_color / gender
    返回：{ok, total, page, pages, results:[...]}
    """
    try:
        # ★ 筛选项要用 getall ★
        # request.query.get() 只返回**第一个**值，
        # 同一类里勾了多个选项时，后面的会被静默丢掉 ——
        # 表现就是"多选只有第一个生效"（网页端不受影响，因为它直接用
        # URLSearchParams.append 发请求）。
        # ⚠️ aiohttp 的 getall() 在键不存在时会**抛 KeyError**（不是返回空表）
        #    必须传第二个参数作默认值。
        params = {
            k: request.query.getall(k, []) if k in _MULTI_FILTERS
            else (request.query.get(k, "") or "")
            for k in ("q", "sort", "page", "seed", "copyright", "hair_color",
                      "hair_length", "eye_color", "gender", "category", "score")
        }
        params["sort"] = params["sort"] or "count"
        params["page"] = params["page"] or "1"
        kind = request.match_info.get("kind", "characters")
        if kind not in _KINDS:
            return web.json_response(
                {"ok": False, "error": f"未知类型：{kind}"}, status=400)
        data = await _animadex_get(f"/api/{_KINDS[kind]}/search", params)
    except Exception as exc:  # noqa: BLE001
        return web.json_response(
            {"ok": False, "error": f"获取列表失败：{exc}"}, status=502)

    return web.json_response({
        "ok": True,
        "total": data.get("total", 0),
        "page": data.get("page", 1),
        "pages": data.get("pages", 1),
        "results": data.get("results", []),
    })


@ROUTES.get("/easy_cn_prompt/{kind}/facets")
async def characters_facets(request: web.Request) -> web.Response:
    """取筛选项。角色：作品/发色/发长/瞳色/性别；艺术家：分类/评分。"""
    kind = request.match_info.get("kind", "characters")
    if kind not in _KINDS:
        return web.json_response({"ok": False, "error": f"未知类型：{kind}"}, status=400)
    try:
        data = await _animadex_get(f"/api/{_KINDS[kind]}/facets", {})
    except Exception as exc:  # noqa: BLE001
        return web.json_response(
            {"ok": False, "error": f"获取筛选项失败：{exc}"}, status=502)
    return web.json_response({"ok": True,
                              "total": data.get("total", 0),
                              "facets": data.get("facets", {})})
