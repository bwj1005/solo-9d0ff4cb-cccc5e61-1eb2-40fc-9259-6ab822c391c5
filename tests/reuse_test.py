#!/usr/bin/env python3
"""成品条目复用专项测试（在原 e2e_test.py 之外追加）。

覆盖：
  R1 打包器：改时间/属主时复用条目，产物与全量打包逐字节一致（DEFLATE）
  R2 打包器：STORE 模式忽略级别，级别不同也可复用且逐字节一致
  R3 打包器：压缩方式/级别/条目顺序变化时指纹不同，不得复用
  R4 打包器：候选成品损坏/缺失时回退全量打包，本轮仍成功
  R5 引擎：只改时间的试跑复用基准成品，标记 reused 且仍计次、仍参与比对下载
  R6 引擎：只改属主、STORE 级别差异的复用；压缩开关/级别/排序切换不复用
  R7 引擎：复用时写盘失败 → 本轮失败，历史 ZIP 仍可按原摘要下载
  R8 HTTP：state 带 reused 标记，首页渲染“复用成品”，复用 ZIP 可下载且与全量包一致
"""
import hashlib
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from packager import zip_packager  # noqa: E402
from web import app as app_module  # noqa: E402
from web.app import app  # noqa: E402
from web.experiment import Experiment, VAR_NAMES  # noqa: E402

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "packager/sample-src")

BASE = {
    "PACK_COMPRESS": "1", "PACK_COMPRESS_LEVEL": "6", "PACK_TIMESTAMP": "1700000000",
    "PACK_SORT": "name", "PACK_OWNER": "1000:1000", "PACK_LOG_LEVEL": "INFO",
}
passed = 0


def check(cond, msg):
    global passed
    if not cond:
        raise AssertionError(msg)
    passed += 1
    print(f"  ✓ {msg}")


def new_experiment():
    work = tempfile.mkdtemp(prefix="reuse-")
    return Experiment(src_dir=SRC, work_dir=work), work


def cfg_of(values):
    return zip_packager.parse_env(dict(values))


def pack_fresh(values, out):
    logs = []
    res = zip_packager.build_zip(SRC, out, cfg_of(values), lambda l, m: logs.append(m))
    return res, logs


def pack_with_donor(values, out, donor):
    logs = []
    res = zip_packager.build_zip(SRC, out, cfg_of(values), lambda l, m: logs.append(m),
                                 donor_path=donor)
    return res, logs


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def raw(path):
    with open(path, "rb") as fh:
        return fh.read()


# ------------------------------------------------- R1 改时间/属主复用（DEFLATE）
print("R1 DEFLATE 下只改时间/属主：复用条目且逐字节一致")
d = tempfile.mkdtemp(prefix="r1-")
try:
    base_zip = os.path.join(d, "base.zip")
    res, _ = pack_fresh(BASE, base_zip)
    check(res["reused"] is False, "无 donor 时全量打包")

    for tag, values in (
        ("timestamp", dict(BASE, PACK_TIMESTAMP="1600000000")),
        ("owner", dict(BASE, PACK_OWNER="33:33")),
        ("both", dict(BASE, PACK_TIMESTAMP="1600000000", PACK_OWNER="0:0")),
        ("loglevel", dict(BASE, PACK_LOG_LEVEL="DEBUG")),
    ):
        fresh = os.path.join(d, f"fresh-{tag}.zip")
        reused = os.path.join(d, f"reuse-{tag}.zip")
        r_fresh, _ = pack_fresh(values, fresh)
        r_reuse, logs = pack_with_donor(values, reused, base_zip)
        check(r_fresh["reused"] is False, f"{tag}: 全量打包未复用")
        check(r_reuse["reused"] is True, f"{tag}: 命中成品复用")
        check(any("复用" in m for m in logs), f"{tag}: 日志写明复用")
        check(raw(fresh) == raw(reused), f"{tag}: 复用产物与全量打包逐字节一致")
        check(sha(fresh) == sha(reused), f"{tag}: SHA-256 相同")
finally:
    shutil.rmtree(d, ignore_errors=True)

# ------------------------------------------------- R2 STORE 忽略级别
print("R2 STORE 模式忽略压缩级别，级别差异仍可复用")
d = tempfile.mkdtemp(prefix="r2-")
try:
    st_a = dict(BASE, PACK_COMPRESS="0", PACK_COMPRESS_LEVEL="9")
    st_b = dict(BASE, PACK_COMPRESS="0", PACK_COMPRESS_LEVEL="1",
                PACK_TIMESTAMP="1650000000", PACK_OWNER="7:7")
    donor = os.path.join(d, "store9.zip")
    fresh = os.path.join(d, "store1-fresh.zip")
    reused = os.path.join(d, "store1-reuse.zip")
    pack_fresh(st_a, donor)
    r_fresh, _ = pack_fresh(st_b, fresh)
    r_reuse, _ = pack_with_donor(st_b, reused, donor)
    check(r_reuse["reused"] is True, "STORE 下级别不同（1 vs 9）仍判定可复用")
    check(raw(fresh) == raw(reused), "STORE 复用产物与全量打包逐字节一致")
    check(r_fresh["fingerprint"] == r_reuse["fingerprint"], "STORE 指纹不含级别，两者相同")

    # 链式复用：复用产物本身再作为 donor，结果仍与全量打包逐字节一致
    chain = os.path.join(d, "store-chain.zip")
    st_c = dict(st_b, PACK_OWNER="200:200", PACK_TIMESTAMP="1710000000")
    r_chain, _ = pack_with_donor(st_c, chain, reused)
    check(r_chain["reused"] is True, "复用产物可再次作为 donor（链式复用）")
    fresh_chain = os.path.join(d, "store-chain-fresh.zip")
    pack_fresh(st_c, fresh_chain)
    check(raw(chain) == raw(fresh_chain), "链式复用产物与全量打包逐字节一致")

    # DEFLATE 下级别不同则不可复用
    dl = dict(BASE, PACK_COMPRESS_LEVEL="9", PACK_TIMESTAMP="1650000000")
    fresh_dl = os.path.join(d, "dl-fresh.zip")
    reuse_dl = os.path.join(d, "dl-reuse.zip")
    pack_fresh(dl, fresh_dl)
    r_dl, _ = pack_with_donor(dl, reuse_dl, donor)
    check(r_dl["reused"] is False, "DEFLATE 级别不同（6 vs 9）不得复用 STORE 成品")
finally:
    shutil.rmtree(d, ignore_errors=True)

# ------------------------------------------------- R3 指纹差异 → 不复用
print("R3 压缩方式/条目顺序变化时不得复用；级别由引擎指纹层把关")
d = tempfile.mkdtemp(prefix="r3-")
try:
    donor = os.path.join(d, "base.zip")
    pack_fresh(BASE, donor)
    base_fp = cfg_of(BASE)
    names = zip_packager._iter_files(SRC, "name")
    fp_base = zip_packager.reuse_fingerprint(names, base_fp)

    # 打包器层：可从成品字节识别的差异（压缩方式、条目顺序）必须拒绝复用
    pack_cases = {
        "switch-to-store": dict(BASE, PACK_COMPRESS="0"),
        "sort-reverse": dict(BASE, PACK_SORT="reverse"),
    }
    for tag, values in pack_cases.items():
        c = cfg_of(values)
        n = zip_packager._iter_files(SRC, str(c["sort"]))
        fp = zip_packager.reuse_fingerprint(n, c)
        check(fp != fp_base, f"{tag}: 指纹与基准不同")
        out = os.path.join(d, f"{tag}.zip")
        r, _ = pack_with_donor(values, out, donor)
        check(r["reused"] is False, f"{tag}: 指纹不同 → 全量打包")
        solo = os.path.join(d, f"{tag}-solo.zip")
        pack_fresh(values, solo)
        check(raw(out) == raw(solo), f"{tag}: 未复用路径产物正确")

    # 引擎指纹层：DEFLATE 级别不在 ZIP 格式里，级别一致性由指纹保证
    fp_lvl9 = zip_packager.reuse_fingerprint(
        names, cfg_of(dict(BASE, PACK_COMPRESS_LEVEL="9"))
    )
    check(fp_lvl9 != fp_base, "DEFLATE 级别 6→9 指纹不同，引擎不会选为 donor")
    fp_store9 = zip_packager.reuse_fingerprint(
        names, cfg_of(dict(BASE, PACK_COMPRESS="0", PACK_COMPRESS_LEVEL="9"))
    )
    fp_store1 = zip_packager.reuse_fingerprint(
        names, cfg_of(dict(BASE, PACK_COMPRESS="0", PACK_COMPRESS_LEVEL="1"))
    )
    check(fp_store9 == fp_store1, "STORE 指纹不含级别：级别 9 与 1 指纹相同")
finally:
    shutil.rmtree(d, ignore_errors=True)

# ------------------------------------------------- R4 损坏/缺失 donor 回退
print("R4 donor 损坏或缺失：回退全量打包，本轮成功")
d = tempfile.mkdtemp(prefix="r4-")
try:
    good = os.path.join(d, "good.zip")
    pack_fresh(BASE, good)

    broken = os.path.join(d, "broken.zip")
    with open(broken, "wb") as fh:
        fh.write(b"this is not a zip file at all")
    out1 = os.path.join(d, "out1.zip")
    r1, logs1 = pack_with_donor(dict(BASE, PACK_TIMESTAMP="1600000000"), out1, broken)
    check(r1["reused"] is False and os.path.isfile(out1), "损坏 donor → 回退全量打包且产物存在")
    check(any("回退" in m for m in logs1), "损坏 donor 日志说明回退")

    out2 = os.path.join(d, "out2.zip")
    r2, _ = pack_with_donor(dict(BASE, PACK_TIMESTAMP="1600000000"), out2,
                            os.path.join(d, "missing.zip"))
    check(r2["reused"] is False and os.path.isfile(out2), "缺失 donor → 回退全量打包")
    check(raw(out1) == raw(out2), "两条回退路径产物一致且正确")

    # 截断的 donor（zip 存在但条目数据被截断）
    truncated = os.path.join(d, "trunc.zip")
    data = raw(good)
    with open(truncated, "wb") as fh:
        fh.write(data[: len(data) // 2])
    out3 = os.path.join(d, "out3.zip")
    r3, _ = pack_with_donor(dict(BASE, PACK_TIMESTAMP="1600000000"), out3, truncated)
    check(r3["reused"] is False and os.path.isfile(out3), "截断 donor → 回退全量打包")

    # 源码内容已变更：donor 条目的 CRC 与当前源码不符 → 拒绝复用
    src_copy = os.path.join(d, "src-copy")
    shutil.copytree(SRC, src_copy)
    donor_sc = os.path.join(d, "sc-donor.zip")
    pack_fresh(BASE, donor_sc)
    target = os.path.join(src_copy, "data", "table.csv")
    with open(target, "ab") as fh:
        fh.write(b"9999,item-9999,99\n")  # 改写源码，donor 已过期
    out_sc = os.path.join(d, "sc-out.zip")
    changed_cfg = cfg_of(dict(BASE, PACK_TIMESTAMP="1600000000"))
    logs_sc: list[str] = []
    r_sc = zip_packager.build_zip(
        src_copy, out_sc, changed_cfg,
        lambda l, m: logs_sc.append(m), donor_path=donor_sc
    )
    check(r_sc["reused"] is False, "源码变更后 CRC 不符 → 拒绝复用旧成品")
    check(any("全量打包" in m for m in logs_sc), "日志说明回退全量打包")
    # 用变更后的源码独立打包做交叉验证
    valid_sc = os.path.join(d, "sc-valid.zip")
    zip_packager.build_zip(src_copy, valid_sc, changed_cfg, lambda l, m: None)
    check(raw(out_sc) == raw(valid_sc), "拒绝复用后的全量打包产物正确")
finally:
    shutil.rmtree(d, ignore_errors=True)

# ------------------------------------------------- R5 引擎：改时间复用 + 计次/比对
print("R5 引擎：仅时间不同的试跑复用基准成品，仍计次并逐字节比对")
exp, work = new_experiment()
try:
    repro = dict(BASE, PACK_TIMESTAMP="1672531200")
    st = exp.initialize(BASE, repro, budget=1)
    check(st["candidates_total"] == 1, "只有 TIMESTAMP 一个差异变量 → 1 个候选")
    trial = next(r for r in exp.runs if r.kind == "trial")
    check(trial.reused is True, "试跑复用了基准成品（仅时间不同）")
    check(trial.reused_from == "baseline", f"复用来源标注为 baseline，实际 {trial.reused_from}")
    check(st["budget_used"] == 1, "复用仍消耗一次试跑次数")
    check(trial.ok and trial.match_baseline is True, "复用轮仍做逐字节比对且结论为一致")
    check(raw(trial.zip_path) == raw(exp.baseline_run.zip_path), "复用 ZIP 与基准 ZIP 逐字节相同")
    check(st["reused_trials"] == 1, "状态里复用轮次计数为 1")
    # 复用产物独立全量打包交叉验证
    solo = os.path.join(work, "solo-check.zip")
    merged = dict(repro)
    merged["PACK_TIMESTAMP"] = BASE["PACK_TIMESTAMP"]
    pack_fresh(merged, solo)
    check(raw(solo) == raw(trial.zip_path), "复用轮产物与按本轮参数单独打包逐字节一致")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ------------------------------------------- R5b 链式复用：新成品可被后续轮复用
print("R5b 链式复用：全量打包产出的新指纹成品，被后续同指纹轮次复用")
exp, work = new_experiment()
try:
    # 基准/复现同为 STORE，差异为排序与属主：
    # 单改 SORT 轮的指纹（升序 STORE）与基准相同 → 复用 baseline；
    # 单改 OWNER 轮的指纹（降序 STORE）与复现原始包相同 → 复用 repro；
    # 双变量 SORT+OWNER 轮为"升序 STORE + 新属主"，条目顺序/压缩与基准同指纹、
    # 属主不进指纹 → 复用基准（属主差异只重写头部）。
    base_store = dict(BASE, PACK_COMPRESS="0")
    repro = dict(base_store, PACK_SORT="reverse", PACK_OWNER="33:33")
    exp.initialize(base_store, repro, budget=2)
    sort_run = next(r for r in exp.runs if r.subset == ["PACK_SORT"])
    own_run = next(r for r in exp.runs if r.subset == ["PACK_OWNER"])
    check(sort_run.reused and sort_run.reused_from == "baseline", "排序轮复用基准成品")
    check(own_run.reused and own_run.reused_from == "repro", "属主轮复用复现原始包")
    exp.add_and_run(1)
    chain = next(r for r in exp.runs
                 if r.kind == "trial" and set(r.subset) == {"PACK_SORT", "PACK_OWNER"})
    check(chain.reused and chain.reused_from == "baseline",
          "双变量轮与基准同指纹（属主不进指纹）→ 复用基准、仅重写属主头部")
    solo = os.path.join(work, "solo-chain.zip")
    pack_fresh(chain.values, solo)
    check(raw(solo) == raw(chain.zip_path), "链式复用产物与独立打包逐字节一致")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ------------------------------------------------- R6 引擎：属主/STORE 复用，切换不复用
print("R6 引擎：属主改动与 STORE 级别差异复用；压缩开关/级别/排序切换不复用")
exp, work = new_experiment()
try:
    repro = dict(BASE, PACK_COMPRESS="0", PACK_COMPRESS_LEVEL="9",
                 PACK_TIMESTAMP="1672531200", PACK_SORT="reverse", PACK_OWNER="33:33")
    st = exp.initialize(BASE, repro, budget=0)
    check(len(st["diff_vars"]) == 5, "5 个差异变量（LOG_LEVEL 不影响字节）")
    st = exp.add_and_run(5)  # 先跑完 5 个单变量候选
    by_subset = {tuple(r.subset): r for r in exp.runs if r.kind == "trial"}
    ts_run = by_subset[("PACK_TIMESTAMP",)]
    own_run = by_subset[("PACK_OWNER",)]
    comp_run = by_subset[("PACK_COMPRESS",)]
    lvl_run = by_subset[("PACK_COMPRESS_LEVEL",)]
    sort_run = by_subset[("PACK_SORT",)]
    check(ts_run.reused and own_run.reused, "只改时间/属主的试跑均复用同指纹成品")
    check(not comp_run.reused, "切换压缩开关（STORE→DEFLATE）压缩方式变化，不复用")
    check(lvl_run.reused, "复现机为 STORE，级别不生效，与 repro 同指纹 → 复用")
    check(lvl_run.reused_from == "repro", "STORE 级别试跑复用复现机原始成品")
    check(not sort_run.reused, "条目顺序变化不复用")
    # DEFLATE 级别变化：试跑把级别覆盖回基准值后，指纹与基准相同 → 复用基准；
    # 而级别 9 的复现原始包指纹不同，引擎绝不会把它选为 donor。
    exp_d, work_d = new_experiment()
    try:
        repro_d = dict(BASE, PACK_COMPRESS_LEVEL="9")
        exp_d.initialize(BASE, repro_d, budget=1)
        dl = next(r for r in exp_d.runs if r.kind == "trial")
        check(dl.reused and dl.reused_from == "baseline",
              "级别覆盖回 6 后指纹同基准 → 复用基准成品，绝不复用级别 9 的 repro")
        check(exp_d.repro_run.fingerprint != dl.fingerprint,
              "级别 9 成品与级别 6 轮次指纹不同，引擎层面无法误配")
        solo_d = os.path.join(work_d, "solo-dl.zip")
        pack_fresh(dl.values, solo_d)
        check(raw(solo_d) == raw(dl.zip_path), "DEFLATE 级别试跑复用产物与独立打包一致")
    finally:
        shutil.rmtree(work_d, ignore_errors=True)
    # 复用轮与全量打包交叉验证
    for r in (ts_run, own_run, lvl_run):
        solo = os.path.join(work, f"solo-{r.run_id}.zip")
        pack_fresh(r.values, solo)
        check(raw(solo) == raw(r.zip_path), f"{r.run_id} 复用产物与独立全量打包一致")
    # COMPRESS+LEVEL 组合继承复现机 reverse 排序 → 降序 DEFLATE 级别 6，
    # 此前降序 DEFLATE 成品只有级别 9（comp_run），级别不同指纹不同 → 全量打包
    st = exp.add_and_run(10)  # 跑双变量组合
    combo = next((r for r in exp.runs
                  if r.kind == "trial"
                  and set(r.subset) == {"PACK_COMPRESS", "PACK_COMPRESS_LEVEL"}), None)
    check(combo is not None, "COMPRESS+LEVEL 双变量候选已执行")
    check(combo.reused is False,
          "降序 DEFLATE 6 无同指纹成品（已有降序 DEFLATE 为级别 9）→ 全量打包")
    solo = os.path.join(work, "solo-combo.zip")
    pack_fresh(combo.values, solo)
    check(raw(solo) == raw(combo.zip_path), "全量打包产物与独立打包逐字节一致")
finally:
    shutil.rmtree(work, ignore_errors=True)

# ------------------------------------------------- R7 复用写盘失败
print("R7 复用时写盘失败：本轮标失败，历史 ZIP 仍可按原摘要下载")
exp, work = new_experiment()
try:
    repro = dict(BASE, PACK_TIMESTAMP="1672531200")
    exp.initialize(BASE, repro, budget=0)
    base_before = raw(exp.baseline_run.zip_path)
    base_sha_before = exp.baseline_run.sha256

    # 让工作目录变成不可写：新 ZIP 无法创建 → 复用写盘必然 OSError
    os.chmod(work, 0o500)
    try:
        st = exp.add_and_run(1)
    finally:
        os.chmod(work, 0o700)
    trial = next(r for r in exp.runs if r.kind == "trial")
    check(trial.ok is False and not trial.reused, "写盘失败的本轮标记为失败且不计为复用")
    check(trial.error.startswith("打包失败"), f"失败原因为写盘错误：{trial.error}")
    check(st["budget_used"] == 1, "失败轮仍计入试跑次数（沿用原计次规则）")
    check(raw(exp.baseline_run.zip_path) == base_before, "基准 ZIP 字节未受影响")
    check(exp.baseline_run.sha256 == base_sha_before, "基准 ZIP 摘要保持不变、仍可下载")
    check(not os.path.isfile(trial.zip_path), "失败轮没有留下半截 ZIP")

    # 恢复可写后同配置重跑（新实验模拟下一轮），复用成功
    exp2 = Experiment(src_dir=SRC, work_dir=tempfile.mkdtemp(prefix="r7b-"))
    try:
        exp2.initialize(BASE, repro, budget=1)
        t2 = next(r for r in exp2.runs if r.kind == "trial")
        check(t2.ok and t2.reused, "恢复写盘后复用成功")
    finally:
        shutil.rmtree(exp2.work_dir, ignore_errors=True)
finally:
    shutil.rmtree(work, ignore_errors=True)

# ------------------------------------------------- R8 HTTP 层
print("R8 HTTP：state/首页/下载链路携带复用信息")
client = app.test_client()
try:
    r = client.post("/api/initialize", json={
        "baseline": BASE,
        "repro": dict(BASE, PACK_TIMESTAMP="1672531200", PACK_OWNER="33:33"),
        "budget": 2,
    })
    check(r.status_code == 200, "initialize 成功")
    data = r.json
    check(data["reused_trials"] >= 1, f"state 暴露复用轮次: {data['reused_trials']}")
    reused_run = next(rr for rr in data["runs"]
                      if rr["kind"] == "trial" and rr["reused"])
    check(reused_run["reused_from"] in ("baseline", "repro"),
          f"JSON 中复用来源指向已有成品: {reused_run['reused_from']}")

    r = client.get("/api/state")
    check(r.status_code == 200 and r.json["reused_trials"] >= 1, "GET state 含复用计数")

    page = client.get("/").get_data(as_text=True)
    check("复用成品" in page and "复用成品轮次" in page, "首页标出复用轮次与说明文案")

    rid = reused_run["run_id"]
    r = client.get(f"/api/runs/{rid}/zip")
    check(r.status_code == 200 and r.mimetype == "application/zip", "复用轮 ZIP 可下载")
    disk = raw(os.path.join(app_module.experiment.work_dir, f"{rid}.zip"))
    check(r.data == disk, "下载内容与磁盘复用 ZIP 一致")
    # 复用轮只覆盖了时间、属主仍为复现值：与按该轮参数独立全量打包的结果逐字节一致
    solo_http = os.path.join(app_module.experiment.work_dir, "http-solo.zip")
    pack_fresh(reused_run["values"], solo_http)
    check(disk == raw(solo_http), "下载的复用 ZIP 与该轮独立全量打包逐字节一致")
    os.remove(solo_http)
finally:
    pass

print(f"\n复用专项全部通过：{passed} 项断言")
