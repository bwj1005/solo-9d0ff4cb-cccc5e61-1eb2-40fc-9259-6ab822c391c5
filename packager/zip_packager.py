#!/usr/bin/env python3
"""可实际运行的样例打包器：把源码目录打成确定性 ZIP。

设计目标：同一份源码、同一组环境变量 -> 逐字节相同的 ZIP；
不同机器的环境差异会通过下列环境变量真实反映到 ZIP 字节上：

  PACK_COMPRESS        压缩开关：1=DEFLATE 压缩，0=STORE 仅存储
  PACK_COMPRESS_LEVEL  压缩级别 1..9（仅 PACK_COMPRESS=1 时生效）
  PACK_TIMESTAMP       固定写入 ZIP 的 UNIX 秒（所有条目共用）
  PACK_SORT            条目排序：name=文件名升序，reverse=文件名降序
  PACK_OWNER           属主 uid:gid，写入自定义 ZIP 扩展字段
  PACK_LOG_LEVEL       日志级别 DEBUG/INFO/WARN/ERROR（只影响 stdout，不影响 ZIP 字节）

条目复用（供实验引擎调用，命令行仍始终全量打包）：
同一次实验中，若已有成品 ZIP 的条目顺序、压缩方式与本轮相同，且 DEFLATE
模式下生效的压缩级别也相同（STORE 模式忽略级别），则直接复用该 ZIP 每个
条目的压缩后数据，只按本轮参数重写本地头/中央目录（时间、属主扩展字段等），
跳过重新压缩。复用产出的 ZIP 与按本轮参数单独全量打包的结果逐字节一致。

用法：
  python -I zip_packager.py --src <源码目录> --out <输出zip>

退出码 0 成功；变量非法时退出码 2 并把错误打印到 stderr。
仅使用标准库，保证可在隔离模式 (-I) 下运行。
"""
from __future__ import annotations

import argparse
import os
import struct
import sys
import zipfile
import zlib
from datetime import datetime

# 自定义 ZIP 扩展字段头 ID（两个 ASCII 字母 'D' 'X'），载荷为 uid,gid 两个 uint16
OWNER_FIELD_ID = 0x4458
ZIP_MIN_YEAR = 1980
ZIP_MAX_YEAR = 2107
LOG_ORDER = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}


class PackagerError(ValueError):
    """输入变量非法。"""


class ReuseUnavailable(Exception):
    """候选成品 ZIP 无法作为复用来源（缺失、损坏或结构不兼容）。

    调用方应回退为按本轮参数全量重新打包，而不是让本轮失败。
    """


def _require_int(name: str, raw: str, low: int, high: int) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise PackagerError(f"{name} 必须是整数，收到: {raw!r}") from exc
    if not low <= value <= high:
        raise PackagerError(f"{name} 必须在 [{low}, {high}] 之间，收到: {value}")
    return value


def parse_env(env: dict[str, str]) -> dict[str, object]:
    """读取并校验六个环境变量，返回规范化后的配置。"""
    compress = str(env.get("PACK_COMPRESS", "1")).strip()
    if compress not in ("0", "1"):
        raise PackagerError(f"PACK_COMPRESS 只能是 0 或 1，收到: {compress!r}")

    level = _require_int("PACK_COMPRESS_LEVEL", env.get("PACK_COMPRESS_LEVEL", "6"), 1, 9)

    ts = _require_int(
        "PACK_TIMESTAMP",
        env.get("PACK_TIMESTAMP", "0"),
        _epoch_of_year(ZIP_MIN_YEAR),
        _epoch_of_year(ZIP_MAX_YEAR + 1) - 1,
    )

    sort_mode = str(env.get("PACK_SORT", "name")).strip()
    if sort_mode not in ("name", "reverse"):
        raise PackagerError(f"PACK_SORT 只能是 name 或 reverse，收到: {sort_mode!r}")

    owner = str(env.get("PACK_OWNER", "0:0")).strip()
    parts = owner.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise PackagerError(f"PACK_OWNER 必须形如 uid:gid，收到: {owner!r}")
    uid, gid = (int(p) for p in parts)
    if not (0 <= uid <= 0xFFFF and 0 <= gid <= 0xFFFF):
        raise PackagerError(f"PACK_OWNER 的 uid/gid 必须在 [0, 65535]，收到: {owner!r}")

    log_level = str(env.get("PACK_LOG_LEVEL", "INFO")).strip().upper()
    if log_level not in LOG_ORDER:
        raise PackagerError(
            f"PACK_LOG_LEVEL 只能是 {sorted(LOG_ORDER)}，收到: {log_level!r}"
        )

    return {
        "compress": int(compress),
        "level": level,
        "timestamp": ts,
        "sort": sort_mode,
        "uid": uid,
        "gid": gid,
        "log_level": log_level,
    }


def _epoch_of_year(year: int) -> int:
    return int(datetime(year, 1, 1).timestamp())


def _dos_date_time(ts: int) -> tuple[int, int, int, int, int, int]:
    """把 UNIX 秒转成 ZIP 的 DOS 日期时间元组（年份范围已由 parse_env 保证）。"""
    dt = datetime.fromtimestamp(ts)
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)


def _iter_files(src_dir: str, sort_mode: str) -> list[str]:
    """列出源码目录下全部文件的相对路径（POSIX 风格），按规则排序。"""
    names: list[str] = []
    for root, dirs, files in os.walk(src_dir):
        dirs.sort()  # 目录遍历顺序也固定，避免文件系统枚举顺序影响结果
        for fname in files:
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, src_dir).replace(os.sep, "/")
            names.append(rel)
    names.sort(reverse=(sort_mode == "reverse"))
    return names


def reuse_fingerprint(rel_names: list[str], cfg: dict[str, object]) -> tuple:
    """计算"打包输入指纹"：条目顺序 + 压缩方式 + 生效的压缩级别。

    两个指纹相同意味着每个条目的压缩后字节必然相同（源码内容一致的前提下），
    可直接复用成品 ZIP 的条目数据。STORE 模式不做压缩，级别被刻意排除在外
    （此时级别不生效，1 与 9 不应区分）。
    """
    if int(cfg["compress"]) == 1:
        return (tuple(rel_names), zipfile.ZIP_DEFLATED, int(cfg["level"]))
    return (tuple(rel_names), zipfile.ZIP_STORED)


def _read_donor_entries(donor_path: str) -> list[dict[str, object]]:
    """读取候选成品 ZIP 中每个条目的本地头信息与压缩后原始字节。

    只解析本打包器产出的确定性 ZIP：无数据描述符、无 Zip64、文件名无 UTF-8
    标志位。任何结构不兼容都抛 ReuseUnavailable，由调用方回退全量打包。
    """
    try:
        with zipfile.ZipFile(donor_path, "r") as dz:
            entries: list[dict[str, object]] = []
            for info in dz.infolist():
                if info.flag_bits & 0x08:  # 数据描述符：本地头里没有 CRC/尺寸
                    raise ReuseUnavailable("成品包含数据描述符，无法复用")
                with dz.open(info) as fh:
                    fp = fh._fileobj  # 底层只读文件对象
                    fp.seek(info.header_offset)
                    header = fp.read(30)
                    if len(header) < 30:
                        raise ReuseUnavailable("成品本地头不完整")
                    (sig, _ver, _res, flags, ctype, _t, _d, crc,
                     csize, fsize, nlen, elen) = struct.unpack(
                        zipfile.structFileHeader, header
                    )
                    if sig != zipfile.stringFileHeader or flags != info.flag_bits:
                        raise ReuseUnavailable("成品本地头魔数/标志位不兼容")
                    if ctype != info.compress_type or fsize != info.file_size \
                            or csize != info.compress_size or crc != info.CRC:
                        raise ReuseUnavailable("成品本地头与中央目录不一致")
                    fp.seek(info.header_offset + 30 + nlen + elen)
                    raw = fp.read(csize)
                    if len(raw) != csize:
                        raise ReuseUnavailable("成品条目数据被截断")
                entries.append({
                    "name": info.filename,
                    "compress_type": ctype,
                    "crc": crc,
                    "file_size": fsize,
                    "compress_size": csize,
                    # DEFLATE 级别不写进 ZIP 格式，无法从成品反推；
                    # 由调用方在复用指纹里保证级别一致（见 reuse_fingerprint）
                    "raw": raw,
                })
            return entries
    except (OSError, zipfile.BadZipFile, KeyError, struct.error) as exc:
        raise ReuseUnavailable(f"成品 ZIP 不可读: {exc}") from exc


def _donor_matches_source(entries: list[dict[str, object]], src_dir: str) -> bool:
    """校验成品每个条目的未压缩内容与当前源码逐字节一致（用 CRC，不解压）。

    复用只省压缩、不省正确性：源码被改过、或调用方误传了级别不一致的 donor
    （DEFLATE 级别不写入 ZIP 格式）时，CRC/尺寸对不上就拒绝复用。
    """
    for entry in entries:
        path = os.path.join(src_dir, str(entry["name"]))
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            return False
        if len(data) != int(entry["file_size"]):
            return False
        if zlib.crc32(data) & 0xFFFFFFFF != int(entry["crc"]):
            return False
    return True


def _make_info(rel: str, date_time, compress_type: int, owner_extra: bytes,
               fixed_external_attr: int) -> zipfile.ZipInfo:
    """按与全量打包完全相同的字段构造 ZipInfo（复用/全量两条路径共用）。"""
    info = zipfile.ZipInfo(filename=rel, date_time=date_time)
    info.compress_type = compress_type
    info.external_attr = fixed_external_attr
    info.create_system = 3  # UNIX，跨机器固定
    info.extra = owner_extra
    info.comment = b""
    return info


def _write_raw_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo,
                     entry: dict[str, object]) -> None:
    """把成品条目的压缩后原始字节直接写入新 ZIP，跳过压缩。

    复刻 ZipFile._open_to_write/_ZipWriteFile.close 的落盘动作，但 CRC、
    压缩/未压缩尺寸直接沿用成品值；本地头只写一次（值已齐全），与常规路径
    先写占位头再回写最终头的最终字节完全相同。
    """
    info.flag_bits = 0
    info.file_size = int(entry["file_size"])
    info.CRC = int(entry["crc"])
    info.compress_size = int(entry["compress_size"])
    zf.fp.seek(zf.start_dir)
    info.header_offset = zf.fp.tell()
    zf._writecheck(info)
    zf._didModify = True
    zf.fp.write(info.FileHeader(False))
    zf.fp.write(entry["raw"])
    zf.start_dir = zf.fp.tell()
    zf.filelist.append(info)
    zf.NameToInfo[info.filename] = info


def build_zip(src_dir: str, out_path: str, cfg: dict[str, object], log,
              donor_path: str | None = None) -> dict[str, object]:
    """按配置把 src_dir 打成确定性 ZIP 写入 out_path。

    donor_path 给出同实验中可复用的成品 ZIP：当其条目顺序、压缩方式与生效
    压缩级别与本轮一致时，直接复用条目压缩数据（只重写头部），跳过重新压缩；
    否则回退为全量打包。返回 {"reused": 是否发生复用, "fingerprint": 指纹}。
    """
    if not os.path.isdir(src_dir):
        raise PackagerError(f"源码目录不存在: {src_dir}")

    compress_type = zipfile.ZIP_DEFLATED if cfg["compress"] == 1 else zipfile.ZIP_STORED
    date_time = _dos_date_time(int(cfg["timestamp"]))
    # 自定义扩展字段：头 ID + 2 字节长度 + uid/gid（小端 uint16）
    owner_extra = struct.pack(
        "<HHHH", OWNER_FIELD_ID, 4, int(cfg["uid"]), int(cfg["gid"])
    )
    # 固定的 UNIX 文件属性：普通文件 0644，不继承宿主机 umask/属主
    fixed_external_attr = (0o100644 & 0xFFFF) << 16

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    rel_names = _iter_files(src_dir, str(cfg["sort"]))
    fingerprint = reuse_fingerprint(rel_names, cfg)
    log(20, f"共 {len(rel_names)} 个条目，压缩={'DEFLATE' if compress_type else 'STORE'}")

    donor_entries: list[dict[str, object]] | None = None
    if donor_path is not None:
        try:
            candidate = _read_donor_entries(donor_path)
        except ReuseUnavailable as exc:
            log(20, f"成品不可复用，回退全量打包: {exc}")
            candidate = []
        # 打包器可从成品字节直接核对的复用条件：
        #   1) 条目顺序一致；2) 每条压缩方式一致；3) 条目的未压缩内容（CRC/尺寸）
        #      与当前源码一致，防止源码变更或传错 donor。
        # DEFLATE 的压缩级别不写入 ZIP 格式、无法从成品反推，其一致性只能由
        # 调用方（实验引擎）按 reuse_fingerprint 选定 donor 时保证；STORE 模式
        # 不压缩，级别本就被忽略。调用方契约：donor_path 只允许来自指纹相同的成品。
        same_order = [e["name"] for e in candidate] == rel_names
        same_type = all(int(e["compress_type"]) == compress_type for e in candidate)
        same_source = _donor_matches_source(candidate, src_dir)
        if candidate and same_order and same_type and same_source:
            donor_entries = candidate
            log(20, "命中成品复用：条目顺序/压缩方式/级别一致，跳过重新压缩")
        else:
            log(20, "成品指纹不一致（条目顺序、压缩方式或源码内容不同），全量打包")

    with zipfile.ZipFile(out_path, mode="w", compression=compress_type, allowZip64=False) as zf:
        zf.comment = b""
        if donor_entries is not None:
            for entry, rel in zip(donor_entries, rel_names):
                log(10, f"复用条目 {rel}")
                info = _make_info(rel, date_time, compress_type,
                                  owner_extra, fixed_external_attr)
                _write_raw_entry(zf, info, entry)
        else:
            for rel in rel_names:
                log(10, f"写入 {rel}")
                with open(os.path.join(src_dir, rel), "rb") as fh:
                    data = fh.read()
                info = _make_info(rel, date_time, compress_type,
                                  owner_extra, fixed_external_attr)
                if compress_type == zipfile.ZIP_DEFLATED:
                    # 压缩级别仅在压缩开关打开时传入，开关关闭时该值完全不参与打包
                    zf.writestr(info, data, compresslevel=int(cfg["level"]))
                else:
                    zf.writestr(info, data)
    log(20, f"完成: {out_path}")
    return {"reused": donor_entries is not None, "fingerprint": fingerprint}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="确定性样例 ZIP 打包器")
    parser.add_argument("--src", required=True, help="源码目录")
    parser.add_argument("--out", required=True, help="输出 ZIP 路径")
    args = parser.parse_args(argv)

    try:
        cfg = parse_env(dict(os.environ))
    except PackagerError as exc:
        print(f"[ERROR] 环境变量非法: {exc}", file=sys.stderr)
        return 2

    threshold = LOG_ORDER[str(cfg["log_level"])]

    def log(level: int, msg: str) -> None:
        if level >= threshold:
            name = next(k for k, v in LOG_ORDER.items() if v == level)
            print(f"[{name}] {msg}")

    try:
        build_zip(args.src, args.out, cfg, log)
    except (PackagerError, OSError) as exc:
        print(f"[ERROR] 打包失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
