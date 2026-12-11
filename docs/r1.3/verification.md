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

## 语义层：由绑定和目录决定的规则

以下检查针对已知夹具。绑定上下文独立提供预期平台、codec 和 revision。epoch 校验逐条检查时间戳，页末水位核对最后一条；feed ID 示例按升序核对页末。真实 reader 还需用持久化前水位、时隙、租约和令牌验证推进，属于 A4/A7。样例限定使用 example.org，实际适配器应执行各平台的 URL 脱敏规则。

```pycon
>>> contexts = {
...     "werss-via-miniflux": ("miniflux.after_id", None),
...     feed: ("miniflux.after_id", None),
...     note: ("xhs.poll_slot", "xiaohongshu"),
...     watch: ("changedetection.epoch", None),
...     text: ("changedetection.epoch", None),
... }
>>> definitions = {(d["metric_id"], d["definition_version"]): d for d in extra["definitions"]}
>>> assert len(definitions) == len(extra["definitions"])
>>> def metric_error(items, platform):
...     seen = set()
...     for m in items:
...         key = m["metric_id"]
...         if key in seen:
...             return "duplicate_metric"
...         seen.add(key)
...         definition = definitions.get((key, m["definition_version"]))
...         if not definition or key.split(".")[0] != platform or m["raw_name"] != definition["raw_name"]:
...             return "metric_definition"
>>> def page_error(name, page):
...     codec, platform = contexts[name]
...     if (page["binding_id"], page["expected_revision"]) != (pages[name]["binding_id"], 0):
...         return "binding"
...     cp = page["next_checkpoint"]
...     if (cp["codec"], cp["version"]) != (codec, 1):
...         return "checkpoint"
...     keys, positions = set(), []
...     for record in page["records"]:
...         fact, key = record["payload"], record["record_key"]
...         identity = (page["binding_id"], fact["kind"], key)
...         if identity in keys:
...             return "duplicate_record"
...         keys.add(identity)
...         url = urlsplit(record["evidence_url"])
...         if url.hostname != "example.org" or url.username or url.password or url.query or url.fragment:
...             return "unsafe_fixture_url"
...         if codec == "changedetection.epoch":
...             if Decimal(key) != Decimal(str(datetime.fromisoformat(record["observed_at"]).timestamp())):
...                 return "snapshot_time"
...             positions.append(int(key))
...         elif codec == "miniflux.after_id":
...             positions.append(int(key))
...         elif key != record["subject"]["key"] + "@" + str(cp["state"].get("completed_slot")):
...             return "slot"
...         if fact["kind"] == "engagement.sample":
...             error = metric_error(fact["metrics"], platform)
...             if error:
...                 return error
...     if positions:
...         field = "timestamp" if codec == "changedetection.epoch" else "entry_id"
...         if positions != sorted(set(positions)) or cp["state"] != {field: positions[-1]}:
...             return "watermark"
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

```

记录身份按 (binding_id, kind, record_key) 判断；同一笔记的两种事实可共享 record_key。跨页重放须查询已提交证据：同键同规范化事实复用，同键异文报冲突。指标身份仅按同一快照内的 metric_id 判断；即使读数不同或定义版本不同，第二项仍重复。JSON Schema 的 uniqueItems 无法表达这一部分键约束。

## 扩展与比较的对照

B 站和抖音在此验证载荷与指标目录，未创建在线绑定或新适配器。商品扩展示例提供同次采样的字段；基础 restock 样例仍保留空销量和缺省评价。对评分使用十进制核对量表。

```pycon
>>> fragment = {"$schema": schema["$schema"], "$defs": schema["$defs"], "$ref":"#/$defs/payload"}
>>> facts = Draft202012Validator(fragment, format_checker=fmt)
>>> for platform, fact in extra["metric_samples"].items():
...     facts.validate(fact)
...     assert metric_error(fact["metrics"], platform) is None
>>> assert len(extra["metric_samples"]["bilibili"]["metrics"]) == 3
>>> assert metric_error(extra["metric_samples"]["douyin"]["metrics"], "bilibili") == "metric_definition"
>>> group, = extra["comparison_groups"]
>>> assert set(group["members"]) == {"bilibili.plays@1","douyin.plays@1"}
>>> assert group["status"] == "candidate" and group["approved_comparisons"] == []
>>> def can_compare(group, members, operation, context, at):
...     if group["status"] != "reviewed" or not members <= set(group["members"]):
...         return False
...     return any(set(rule["pair"]) == members and rule["operation"] == operation
...                and rule["context"] == context and rule["status"] == "approved"
...                and rule["reviewer"] and rule["evidence_ref"]
...                and datetime.fromisoformat(rule["from"]) <= at < datetime.fromisoformat(rule["until"])
...                for rule in group["approved_comparisons"])
>>> pair = set(group["members"])
>>> at = datetime.fromisoformat("2026-12-12T01:00:00Z")
>>> assert not can_compare(group, pair, "trend", "fixture/exact", at)
>>> rule = dict(pair=sorted(pair), operation="trend", context="fixture/exact", status="approved",
...             reviewer="fixture", evidence_ref="fixture-only", until="2026-12-13T00:00:00Z")
>>> rule["from"] = "2026-12-12T00:00:00Z"
>>> synthetic = dict(group, status="reviewed", approved_comparisons=[rule])
>>> assert can_compare(synthetic, pair, "trend", "fixture/exact", at)
>>> assert not can_compare(synthetic, pair, "sum", "fixture/exact", at)
>>> assert not can_compare(synthetic, pair, "trend", "fixture/display", at)
>>> assert not can_compare(synthetic, pair, "trend", "fixture/exact", datetime.fromisoformat(rule["until"]))
>>> offer = extra["offer_sample"]
>>> facts.validate(offer)
>>> def valid_rating(r):
...     low, high, value = (Decimal(r[k]) for k in ("scale_min", "scale_max", "value"))
...     return low < high and low <= value <= high
>>> assert valid_rating(offer["reviews"]["rating"])
>>> assert not valid_rating(dict(offer["reviews"]["rating"], value="6"))
>>> no_basis = deepcopy(offer)
>>> del no_basis["sales_basis"]
>>> assert not facts.is_valid(no_basis)

```

**后续 CI 验收。** 实施 PR 把上述命令设为独立必过 job，先验 Schema、格式插件和夹具，再执行语义及重复键用例，任一失败返回非零。A2/A3 再以真实 validator、注册表和 Writer 运行同一夹具，替换示例中的断言逻辑；额外注入未批准/已过期的比较请求、乱序重放与同键异文。A7/A9 在隔离 PostgreSQL 中核对失败前后写入数、游标和旧接口。现有 Docker CI 的绿色结果仅覆盖原部署回归。
