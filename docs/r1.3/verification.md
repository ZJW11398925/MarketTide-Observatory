# 数据页契约的可重复验证

在仓库根目录执行以下命令。依赖限于文档验收环境；不需要账号、数据库或容器。命令执行本文全部示例，失败返回非零。需要逐项检查结果时，在 `doctest` 后加 `-v`。

```sh
uv run --no-project --python 3.13 --with "jsonschema[format]==4.26.0" python -X utf8 -m doctest docs/r1.3/verification.md
```

**首轮记录。** 在提交 `6147575` 的 1.0 草案上，本地校验了五份完整页；对每个反例先深拷贝相应正例，只改变下表代码中的一个条件，再断言拒收。额外检查了页内记录键、样例 URL、商品页的 epoch 和相对文档链接。首轮 CI 执行的是部署回归。以下将同一组正/反例移植到 2.0：互动字段按数组内对应读数变异，未知版本改为 99.0。第二轮增加了目录查找、重复指标身份和扩展载荷对照。

## 结构层：五份完整页及十六个独立变体

使用 Draft 2020-12，对 Schema 本身先做 `check_schema`。显式提供 FormatChecker 并检查 uri、uuid、date-time 三个检查器均已安装；缺失插件即失败。仅依赖 Schema 的 format 标记不会自动执行格式校验。[jsonschema 格式验证说明](https://python-jsonschema.readthedocs.io/en/stable/validate/#validating-formats)

```pycon
>>> import json
>>> from copy import deepcopy
>>> from datetime import datetime
>>> from decimal import Decimal
>>> from pathlib import Path
>>> from urllib.parse import urlsplit
>>> from jsonschema import Draft202012Validator, FormatChecker
>>> folder = Path("docs/r1.3")
>>> def read(name):
...     return json.loads((folder / name).read_text(encoding="utf-8"))
>>> schema, pages, extra = map(read, ("page.schema.json", "examples.json", "review-examples.json"))
>>> fmt = FormatChecker()
>>> assert {"uri", "uuid", "date-time"} <= fmt.checkers.keys()
>>> Draft202012Validator.check_schema(schema)
>>> validator = Draft202012Validator(schema, format_checker=fmt)
>>> def check_pages(values):
...     for page in values:
...         validator.validate(page)
>>> assert len(pages) == 5
>>> check_pages(pages.values())
>>> feed, note, watch, text = "rsshub-via-miniflux", "xiaohongshu-detail", "changedetection-history", "changedetection-text"
>>> def payload(page, index=0):
...     return page["records"][index]["payload"]
>>> def reading(page, index):
...     return payload(page, 1)["metrics"][index]["reading"]
>>> variants = [
...     (feed, lambda p: p.pop("binding_id")),
...     (feed, lambda p: p.update(unknown=True)),
...     (feed, lambda p: p.update(contract_version="99.0")),
...     (feed, lambda p: p.update(binding_id="bad")),
...     (feed, lambda p: p["records"][0].update(observed_at="2026-12-12T01:00:00")),
...     (feed, lambda p: p.update(records=p["records"] * 201)),
...     (feed, lambda p: p.update(records=[], has_more=True)),
...     (feed, lambda p: p.update(health="upstream_warning")),
...     (watch, lambda p: payload(p)["price"].update(amount="-1.25")),
...     (watch, lambda p: payload(p)["price"].pop("currency")),
...     (note, lambda p: reading(p, 0).update(raw=None)),
...     (note, lambda p: reading(p, 1).update(value=2.5)),
...     (note, lambda p: reading(p, 1).update(value=-1)),
...     (text, lambda p: payload(p).update(kind="novel.fact")),
...     (text, lambda p: p["records"][0].update(evidence_grade="A")),
...     (text, lambda p: p["records"][0].update(evidence_url="file:///tmp/example")),
... ]
>>> assert len(variants) == 16
>>> for case, (name, mutate) in enumerate(variants, 1):
...     page = deepcopy(pages[name])
...     _ = mutate(page)
...     assert not validator.is_valid(page), (case, name)

```

## 语义层与注册边界

下列断言仅用于复核文档夹具。领取上下文由独立测试数据给出，含目标、上次进度与预期页标识。每个 codec 声明自己的封闭状态与推进规则。新的字符串分页夹具在公共校验函数定义后注册，模拟上游确认的续页标识。真实采集器还须按 A7 核对领取令牌及事务内的实际进度。

```pycon
>>> import re
>>> instant = datetime.fromisoformat
>>> definitions = {(d["metric_id"], d["definition_version"]): d for d in extra["definitions"]}
>>> assert len(definitions) == len(extra["definitions"])
>>> def effective(d, when):
...     return (d["definition_status"] in {"active","retired"} and instant(d["effective_from"]) <= when
...             and (d["effective_to"] is None or when < instant(d["effective_to"])))
>>> from scripts.ingestion.contract import exact_ok, valid_rating, validator as live_validator
>>> check = [live_validator.validate(p) for p in pages.values()]
>>> for name, mutate in variants:
...     page = deepcopy(pages[name])
...     _ = mutate(page)
...     assert not live_validator.is_valid(page)
>>> def metric_error(items, platform, when, scope, source, source_version):
...     seen = set()
...     for m in items:
...         key = m["metric_id"]
...         if key in seen:
...             return "duplicate_metric"
...         seen.add(key)
...         d = definitions.get((key, m["definition_version"]))
...         if not d or key.split(".")[0] != platform or (d["raw_name"],d["scope"],d["source"]) != (m["raw_name"],scope,source):
...             return "metric_definition"
...         if d['source_schema_version'] != source_version or not effective(d, when):
...             return "definition_period"
...         if not exact_ok(m["reading"]):
...             return "reading"
>>> def sequence(field):
...     def check(records, state, ctx):
...         positions = [r["record_key"] for r in records]
...         if any(not re.fullmatch("[1-9][0-9]*", k) for k in positions):
...             return False
...         ids = list(map(int,positions))
...         return (type(state.get(field)) is int and ids == sorted(set(ids))
...                 and ids[0] > ctx["previous"][field] and state == {field:ids[-1]})
...     return check
>>> def check_slot(records, state, ctx):
...     slot = ctx["slot"]
...     previous = ctx["previous"]["completed_slot"]
...     return (state == {"completed_slot":slot} and (previous is None or instant(slot) > instant(previous))
...             and all(r["record_key"] == ctx["target"]+"@"+slot for r in records))
>>> def fixed_subject(record, ctx):
...     return record["subject"] == {"namespace":ctx["namespace"],"key":ctx["target"]}
>>> def feed_subject(record, ctx):
...     return record["subject"] == {"namespace":ctx["namespace"],"key":record["record_key"]}
>>> def watch_time(record, ctx):
...     if not re.fullmatch("[1-9][0-9]*", record["record_key"]) or int(record["record_key"]) != instant(record["observed_at"]).timestamp():
...         return "snapshot_time"
>>> def detail(records):
...     if len(records) != 2 or {r["payload"]["kind"] for r in records} != {"content.seen","engagement.sample"}:
...         return "fact_set"
...     if len({(r["record_key"],r["observed_at"],r["evidence_url"]) for r in records}) != 1:
...         return "group"
>>> slot = "2026-12-12T01:00:00Z"
>>> def context(n, codec, namespace, previous, **kw):
...     return dict(binding_id=f"00000000-0000-4000-8000-{n:012}",revision=0,source_version='fixture-1',profile=n,codec=(codec,1),namespace=namespace,previous=previous,**kw)
>>> contexts = {
...     "werss-via-miniflux":context(1,"miniflux.after_id","miniflux:demo:feed:11",{"entry_id":20}),
...     feed:context(2,"miniflux.after_id","miniflux:demo:feed:12",{"entry_id":20}),
...     note:context(3,"xhs.poll_slot","xiaohongshu:note",{"completed_slot":None},target="note-7",slot=slot,metric_scope=("xiaohongshu","note","detail.interactInfo")),
...     watch:context(4,"changedetection.epoch","changedetection:demo:watch",{"timestamp":0},target="watch-3"),
...     text:context(5,"changedetection.epoch","changedetection:demo:watch",{"timestamp":0},target="watch-4"),
... }
>>> def policy(kinds, identity, transition, *, group=None, check=None, empty=True, more=True):
...     return dict(kinds=kinds,identity=identity,transition=transition,group=group,check=check,empty=empty,more=more)
>>> codec_examples = {
...     ("miniflux.after_id",1):policy({"content.seen"},feed_subject,sequence("entry_id")),
...     ("changedetection.epoch",1):policy({"offer.sample","page.change"},fixed_subject,sequence("timestamp"),check=watch_time),
...     ("xhs.poll_slot",1):policy({"content.seen","engagement.sample"},fixed_subject,check_slot,group=detail,empty=False,more=False),
... }
>>> registry = {(ctx["profile"],ctx["codec"]):codec_examples[ctx["codec"]] for ctx in contexts.values()}
>>> def page_error(name, page):
...     ctx, cp = contexts[name], page["next_checkpoint"]
...     if (page["binding_id"],page["expected_revision"]) != (ctx["binding_id"],ctx["revision"]):
...         return "binding"
...     rules = registry.get((ctx["profile"],ctx["codec"]))
...     if not rules or (cp["codec"],cp["version"]) != ctx["codec"]:
...         return "checkpoint"
...     records, state = page["records"], cp["state"]
...     if not records:
...         if not rules["empty"] or page["has_more"] or json.dumps(state,sort_keys=True) != json.dumps(ctx["previous"],sort_keys=True):
...             return "empty_page"
...         return None
...     if page["has_more"] and not rules["more"]:
...         return "pagination"
...     keys = set()
...     for record in records:
...         fact = record["payload"]
...         identity = (page["binding_id"], fact["kind"], record["record_key"])
...         if identity in keys:
...             return "duplicate_record"
...         keys.add(identity)
...         url = urlsplit(record["evidence_url"])
...         if url.hostname != "example.org" or url.username or url.password or url.query or url.fragment:
...             return "unsafe_fixture_url"
...         if fact["kind"] not in rules["kinds"]:
...             return "capability"
...         if not rules["identity"](record,ctx):
...             return "target"
...         if rules["check"]:
...             error = rules["check"](record,ctx)
...             if error:
...                 return error
...         if fact["kind"] == "engagement.sample":
...             platform, scope, source = ctx["metric_scope"]
...             error = metric_error(fact["metrics"],platform,instant(record["observed_at"]),scope,source,ctx['source_version'])
...             if error:
...                 return error
...         reviews = fact.get("reviews",{})
...         if "count" in reviews and not exact_ok(reviews["count"]):
...             return "reading"
...         if "rating" in reviews and not valid_rating(reviews["rating"]):
...             return "rating"
...     if len({k[2] for k in keys}) > 100:
...         return "page_limit"
...     if rules["group"]:
...         error = rules["group"](records)
...         if error:
...             return error
...     if not rules["transition"](records,state,ctx):
...         return "watermark"
>>> assert all(page_error(name, page) is None for name, page in pages.items())
>>> def reject_semantically(name, mutate, expected):
...     page = deepcopy(pages[name])
...     mutate(page)
...     validator.validate(page)
...     assert page_error(name, page) == expected
>>> def duplicate_metric(page):
...     items = payload(page, 1)["metrics"]
...     items.append(dict(items[1], reading={"quality":"exact", "raw":"2", "value":2}))
>>> reject_semantically(note, duplicate_metric, "duplicate_metric")
>>> reject_semantically(note, lambda p: payload(p, 1)["metrics"][0].update(definition_version=99), "metric_definition")
>>> reject_semantically(note, lambda p: payload(p, 1)["metrics"][0].update(raw_name="anotherField"), "metric_definition")
>>> reject_semantically(feed, lambda p: p["records"].append(deepcopy(p["records"][0])), "duplicate_record")
>>> reject_semantically(feed, lambda p: p["next_checkpoint"].update(codec="changedetection.epoch"), "checkpoint")
>>> reject_semantically(watch, lambda p: p["records"][0].update(observed_at="2026-12-12T01:00:01Z"), "snapshot_time")
>>> reject_semantically(watch, lambda p: p["next_checkpoint"]["state"].update(timestamp=0), "watermark")
>>> reject_semantically(note, lambda p: p["records"][0].update(evidence_url="https://example.org/a?xsec_token=fixture"), "unsafe_fixture_url")
>>> def mix_notes(p):
...     p["records"][1]["subject"]["key"] = "note-8"
...     p["records"][1]["record_key"] = "note-8@" + slot
>>> reject_semantically(note, mix_notes, "target")
>>> reject_semantically(note, lambda p:p["records"].pop(), "fact_set")
>>> reject_semantically(note, lambda p:p["next_checkpoint"]["state"].update(token="fixture"), "watermark")
>>> reject_semantically(feed, lambda p:p["records"][0].update(payload=payload(pages[watch])), "capability")
>>> reject_semantically(note, lambda p:reading(p,1).update(raw="9"), "reading")
>>> empty = dict(pages[feed], records=[], next_checkpoint={"codec":"miniflux.after_id","version":1,"state":{"entry_id":20}})
>>> validator.validate(empty)
>>> assert page_error(feed,empty) is None
>>> assert page_error(feed,dict(empty,next_checkpoint=dict(empty["next_checkpoint"],state={"entry_id":999999}))) == "empty_page"
>>> bad = deepcopy(pages[note])
>>> reading(bad,1).update(raw="1.2万+")
>>> assert not validator.is_valid(bad)

```

## 字符串游标及扩展指标

[合成数据页](extension-page.json)以视频指标演示新注册项。夹具声明单目标、单次观测、两个事实和一个非敏感续页标识。测试中使用预先给定的上游结果校验游标，实际适配器需按来源核验续页链路。

```pycon
>>> def continuation(records,state,ctx):
...     return (state == {"continuation":ctx["next"]} and ctx["next"] not in ctx["seen"]
...             and all(r["record_key"] == ctx["capture"] for r in records))
>>> pages["video"] = read("extension-page.json")
>>> contexts["video"] = context(6,"demo.continuation","bilibili:video",{"continuation":"part-A"},target="video-7",next="part-B",seen={"part-A"},capture="capture-37",metric_scope=("bilibili","video","synthetic.video"))
>>> validator.validate(pages["video"])
>>> assert page_error("video",pages["video"]) == "checkpoint"
>>> registry[(6,("demo.continuation",1))] = policy({"content.seen","engagement.sample"},fixed_subject,continuation,group=detail,empty=False)
>>> assert page_error("video",pages["video"]) is None
>>> reject_semantically("video",lambda p:p["next_checkpoint"]["state"].update(continuation="part-A"),"watermark")
>>> reject_semantically("video",lambda p:p["next_checkpoint"]["state"].update(secret="fixture"),"watermark")
>>> expanded = deepcopy(pages["video"])
>>> new_id = "bilibili.fixture_count"
>>> payload(expanded,1)["metrics"].append(dict(metric_id=new_id,definition_version=1,raw_name="测试计数",reading=dict(quality="exact",raw="4",value=4)))
>>> validator.validate(expanded)
>>> assert page_error("video",expanded) == "metric_definition"
>>> definitions[new_id,1] = dict(definitions["bilibili.coins",1],metric_id=new_id,raw_name="测试计数",meaning="合成计数",unit="次")
>>> assert page_error("video",expanded) is None
>>> assert metric_error(payload(expanded,1)["metrics"],"bilibili",instant(slot),"video","synthetic.video","wrong-version") == "definition_period"

```

## 指标生效与授权对照

语义组中的真实候选仍待核实。下文只在独立的合成目录里假定两个指标已有一致的计数口径。查询接收已经通过采集校验的样本、受控目录、方法注册表和操作名。适用窗口取自样本采样时绑定的定义版本；本例限相同时点与已证明相同的滚动窗口。缺失上下文时拒绝比较。

```pycon
>>> fragment = {"$schema": schema["$schema"], "$defs": schema["$defs"], "$ref":"#/$defs/payload"}
>>> facts = Draft202012Validator(fragment, format_checker=fmt)
>>> at = instant(slot)
>>> for platform, fact in extra["metric_samples"].items():
...     facts.validate(fact)
...     assert metric_error(fact["metrics"],platform,at,"video","synthetic.video","fixture-1") is None
>>> assert len(extra["metric_samples"]["bilibili"]["metrics"]) == 3
>>> assert metric_error(extra["metric_samples"]["douyin"]["metrics"],"bilibili",at,"video","synthetic.video","fixture-1") == "metric_definition"
>>> group, = extra["comparison_groups"]
>>> assert group["status"] == "candidate" and group["approved_comparisons"] == []
>>> pair = sorted(group["members"])
>>> samples = [dict(f["metrics"][0],observed_at=slot) for f in extra["metric_samples"].values()]
>>> directory = {f"{k}@{v}":dict(d,window="24h",deduplication="same_fixture_rule") for (k,v),d in definitions.items()}
>>> methods = {"aligned@1":("trend","video","播放","24h","same_fixture_rule")}
>>> def can_compare(g, rows, operation, now, catalog):
...     if g["status"] != "reviewed" or len(rows) != 2:
...         return False
...     refs = sorted(f"{r['metric_id']}@{r['definition_version']}" for r in rows)
...     if len(set(refs)) != 2 or not set(refs) <= set(g["members"]):
...         return False
...     if len({instant(r["observed_at"]) for r in rows}) != 1:
...         return False
...     contexts_seen = set()
...     for row in rows:
...         d = catalog.get(f"{row['metric_id']}@{row['definition_version']}")
...         if not d or not effective(d, instant(row["observed_at"])) or d["definition_status"] != "active":
...             return False
...         if row["reading"]["quality"] != "exact" or not exact_ok(row["reading"]):
...             return False
...         contexts_seen.add((operation,d["scope"],d["unit"],d["window"],d["deduplication"]))
...     for rule in g["approved_comparisons"]:
...         method = methods.get(rule.get("method"))
...         if (method and contexts_seen == {method} and sorted(rule["pair"]) == refs
...             and rule["group"] == (g["id"],g["version"]) and rule["operation"] == operation
...             and rule["status"] == "approved" and rule["reviewer"] and rule["evidence_ref"]
...             and instant(rule["from"]) <= now < instant(rule["until"])):
...             return True
...     return False
>>> rule = dict(pair=pair,group=(group["id"],group["version"]),operation="trend",method="aligned@1",status="approved",
...             reviewer="fixture",evidence_ref="fixture-only",until="2026-12-13T00:00:00Z")
>>> rule["from"] = "2026-12-12T00:00:00Z"
>>> approved = dict(group,status="reviewed",approved_comparisons=[rule])
>>> assert not can_compare(group,samples,"trend",at,directory)
>>> assert can_compare(approved,samples,"trend",at,directory)
>>> assert not can_compare(approved,samples,"sum",at,directory)
>>> assert not can_compare(approved,samples,"trend",instant(rule["until"]),directory)
>>> assert not can_compare(approved,samples,"trend",at,{**directory,pair[0]:dict(directory[pair[0]],scope="other")})
>>> assert not can_compare(approved,samples,"trend",at,{**directory,pair[0]:dict(directory[pair[0]],deduplication="unknown")})
>>> assert not can_compare(dict(approved,version=2),samples,"trend",at,directory)
>>> for invalid in (dict(rule,method="unregistered@1"), dict(rule,status="revoked"), {k:v for k,v in rule.items() if k!="method"}):
...     assert not can_compare(dict(approved,approved_comparisons=[invalid]),samples,"trend",at,directory)
>>> display = dict(samples[0],reading={"quality":"display","raw":"1万+","value":None})
>>> assert not can_compare(approved,[display,samples[1]],"trend",at,directory)
>>> assert not can_compare(approved,samples,"trend",at,{**directory,pair[0]:dict(directory[pair[0]],window="7d")})
>>> assert not can_compare(approved,[dict(samples[0],definition_version=2),samples[1]],"trend",at,directory)
>>> old = dict(directory[pair[0]],definition_status="retired",effective_to=slot)
>>> new = dict(old,definition_version=2,definition_status="active",effective_from=slot,effective_to=None,supersedes_version=1)
>>> assert effective(old,instant("2026-12-12T00:59:59Z")) and not effective(old,at) and effective(new,at)
>>> offer = extra["offer_sample"]
>>> facts.validate(offer)
>>> assert valid_rating(offer["reviews"]["rating"])
>>> assert not valid_rating(dict(offer["reviews"]["rating"], value="6"))
>>> no_basis = deepcopy(offer)
>>> del no_basis["sales_basis"]
>>> assert not facts.is_valid(no_basis)

```

**后续 CI 验收。** 实施 PR 把上述命令设为独立必过 job，先验 Schema、格式插件和夹具，再执行语义及重复键用例，任一失败返回非零。A2/A3 再以真实 validator、注册表和 Writer 运行同一夹具，替换示例中的断言逻辑；额外注入未批准/已过期的比较请求、乱序重放与同键异文。A7/A9 在隔离 PostgreSQL 中核对失败前后写入数、游标和旧接口。现有 Docker CI 的绿色结果仅覆盖原部署回归。
