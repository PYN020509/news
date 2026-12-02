#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""将正式源码构建为身份明确的 Docker 构建目录，现场配置在部署时外置挂载。"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import zipfile


ENTRYPOINT = '''# -*- coding: utf-8 -*-
"""校验外置制品身份后启动采集程序。"""
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import zipfile

artifact = Path(sys.argv[0]).resolve()
with zipfile.ZipFile(artifact) as package:
    manifest = json.loads(package.read("_news_build.json").decode("utf-8"))
expected_version = os.getenv("NEWS_VERSION")
if expected_version and expected_version != manifest["version"]:
    raise SystemExit("配置版本与程序内部版本不一致，已停止启动")
expected_source = os.getenv("NEWS_SOURCE_SHA256")
if expected_source and expected_source.lower() != manifest["source_sha256"]:
    raise SystemExit("配置源码校验值与程序内部清单不一致，已停止启动")
expected_hash = os.getenv("NEWS_ARTIFACT_SHA256")
if expected_hash and hashlib.sha256(artifact.read_bytes()).hexdigest() != expected_hash.lower():
    raise SystemExit("外置程序的 SHA-256 校验失败，已停止启动")
if len(sys.argv) == 2 and sys.argv[1] == "--version":
    print(manifest["version"])
elif len(sys.argv) == 2 and sys.argv[1] == "--manifest":
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
else:
    runpy.run_module("MY", run_name="__main__")
'''


def sha256(data):
    """计算内容校验值。"""
    return hashlib.sha256(data).hexdigest()


def git_value(root, *arguments):
    """读取当前工作目录的 Git 状态，不创建提交或工作树。"""
    return subprocess.check_output(
        ["git", "-C", str(root), *arguments], encoding="utf-8", errors="strict"
    ).strip()


def write_zip_entry(package, name, data):
    """固定 ZIP 元数据，使相同源码可以复现相同制品。"""
    entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    entry.create_system = 3
    entry.external_attr = 0o644 << 16
    entry.compress_type = zipfile.ZIP_DEFLATED
    package.writestr(entry, data)


def read_configuration(path):
    """读取私有现场配置，只返回内存数据，解析失败时不回显原始内容。"""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("私有现场配置存在重复键")
            result[key] = value
        return result

    try:
        content = Path(path).read_bytes()
        configuration = json.loads(content.decode("utf-8-sig"), object_pairs_hook=unique_object)
    except (OSError, UnicodeError, ValueError):
        raise ValueError("私有现场配置无法读取或 JSON 格式无效") from None
    if not isinstance(configuration, dict) or not configuration:
        raise ValueError("私有现场配置必须是非空 JSON 对象")
    for key, value in configuration.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError("私有现场配置包含无效的配置键")
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise ValueError("私有现场配置只允许字符串、数字、布尔值或空值")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("私有现场配置不能包含非有限数字")
    for key in ("NEWS_HOST_DATA_DIR", "NEWS_DATA_DIR"):
        value = configuration.get(key)
        if not isinstance(value, str) or not value.startswith("/") or any(character in value for character in "\r\n"):
            raise ValueError("私有现场配置必须填写 Linux 绝对归档目录：" + key)
    for key in ("NEWS_RUN_UID", "NEWS_RUN_GID"):
        value = configuration.get(key, 10001)
        if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value)) or not 0 <= int(value) <= 2147483647:
            raise ValueError("私有现场配置中的运行账户编号无效：" + key)
    return content, configuration


def configure_release(directory, configuration_path):
    """取得现场实际配置后生成无占位表达式的 Compose，私有配置只读挂载。"""
    from offline_image import read_release

    root = Path(directory).expanduser().resolve()
    manifest, _artifact = read_release(root)
    if "dockerfile/news/gai.conf" not in manifest["build_inputs"]:
        raise ValueError("交付包缺少已核验的 IPv4 配置，请使用包含 gai.conf 的新制品")
    _content, configuration = read_configuration(configuration_path)
    if any(not re.fullmatch(r"(?:NEWS_|ERMS_)[A-Z0-9_]+|TZ", name) for name in configuration):
        raise ValueError("现场配置包含非采集服务参数")
    for name in ("NEWS_DB_HOST", "NEWS_DB_USER", "NEWS_DB_PASSWORD", "NEWS_DB_NAME", "NEWS_HTTP_HOST"):
        value = configuration.get(name)
        if (not isinstance(value, str) or not value.strip()
                or re.fullmatch(r"__[A-Z0-9_]+__", value) or "${" in value):
            raise ValueError("必须填写已核实的现场配置：" + name)
    for name in ("NEWS_DB_PORT", "NEWS_HTTP_PORT"):
        value = configuration.get(name)
        if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value)) or not 1 <= int(value) <= 65535:
            raise ValueError("必须填写已核实的现场端口：" + name)
    for name in ("NEWS_HOST_DATA_DIR", "NEWS_DATA_DIR"):
        if "${" in configuration[name] or re.search(r"__[A-Z0-9_]+__", configuration[name]):
            raise ValueError("归档目录不得包含待替换表达式：" + name)
    if configuration.get("NEWS_SITE_ID", "imu") != "imu":
        raise ValueError("当前制品仅适用于内蒙古大学，NEWS_SITE_ID 必须为 imu")
    if str(configuration.get("NEWS_FORCE_IPV4", "true")).strip().lower() not in ("true", "1", "yes"):
        raise ValueError("内蒙古大学现场 HTTP 采集必须启用 NEWS_FORCE_IPV4")
    user = str(int(configuration.get("NEWS_RUN_UID", 10001)))
    group = str(int(configuration.get("NEWS_RUN_GID", 10001)))
    # 通用镜像的持久状态目录由固定账户创建，修改运行账户需重新核验目录权限。
    if (user, group) != ("10001", "10001"):
        raise ValueError("当前通用镜像必须使用已核验的运行账户 10001:10001")
    paths = [root / name for name in ("docker-compose.yml", "docker-compose.build.yml", ".env", "dockerfile/news/news.json")]
    if any(path.exists() for path in paths) or (root / "news.json").exists():
        raise ValueError("现场配置已存在，请先备份并核对并发修改，禁止直接覆盖")
    for name, value in (("NEWS_VERSION", manifest["version"]),
                        ("NEWS_ARTIFACT_SHA256", manifest["artifact_sha256"]),
                        ("NEWS_SOURCE_SHA256", manifest["source_sha256"])):
        if name in configuration and configuration[name] != value:
            raise ValueError("现场配置中的制品身份不一致：" + name)
        configuration[name] = value
    configuration.update(NEWS_SITE_ID="imu", NEWS_STATE_DIR="/var/lib/news/state", NEWS_FORCE_IPV4=True)
    compose = {
        "services": {"news": {
            "image": "news-runtime:" + manifest["version"], "platform": "linux/amd64",
            "container_name": "news-" + manifest["version"], "user": user + ":" + group,
            "working_dir": configuration["NEWS_DATA_DIR"], "network_mode": "host",
            "restart": "unless-stopped", "init": False,
            "environment": {"NEWS_CONFIG_FILE": "/app/config/news.json", "NEWS_FORCE_IPV4": "true"},
            "volumes": [
                {"type": "bind", "source": "./dockerfile/news/news.json", "target": "/app/config/news.json", "read_only": True},
                {"type": "bind", "source": "./dockerfile/news/gai.conf", "target": "/etc/gai.conf", "read_only": True},
                {"type": "bind", "source": configuration["NEWS_HOST_DATA_DIR"], "target": configuration["NEWS_DATA_DIR"]},
                {"type": "volume", "source": "news_state", "target": "/var/lib/news/state"},
            ],
            "read_only": True, "tmpfs": ["/tmp:rw,nosuid,nodev,size=1g,mode=1777"],
            "shm_size": "1gb", "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"], "stop_grace_period": "2m",
            "logging": {"driver": "json-file", "options": {"max-size": "20m", "max-file": "5"}},
        }}, "volumes": {"news_state": {}},
    }
    build_compose = {"services": {"news": {"build": {
        "context": "./dockerfile/news", "dockerfile": "Dockerfile",
        "args": {name: manifest[field] for name, field in (
            ("NEWS_VERSION", "version"), ("NEWS_ARTIFACT_SHA256", "artifact_sha256"),
            ("NEWS_SOURCE_SHA256", "source_sha256"))},
    }}}}
    # JSON 属于 YAML 1.2 的合法子集，直接保存可避免额外序列化依赖及插值。
    for path, value in ((paths[0], compose), (paths[1], build_compose), (paths[3], configuration)):
        with path.open("x", encoding="utf-8", newline="\n") as output:
            json.dump(value, output, ensure_ascii=False, indent=2)
            output.write("\n")
        if path.name == "news.json":
            path.chmod(0o600)
    with paths[2].open("x", encoding="utf-8", newline="\n") as output:
        for name in ("NEWS_VERSION", "NEWS_ARTIFACT_SHA256", "NEWS_SOURCE_SHA256"):
            output.write(name + "=" + configuration[name] + "\n")
    paths[2].chmod(0o600)
    return {"directory": str(root), "version": manifest["version"], "configuration": "dockerfile/news/news.json"}


def main():
    """快照当前正式源码，校验成功后原子发布交付目录。"""
    if hasattr(os.sys.stdout, "reconfigure"):
        os.sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="构建正式程序制品和 Docker 构建目录")
    parser.add_argument("--version", help="目标版本，例如 1.0.0；实际版本追加源码身份")
    parser.add_argument("--output", default="dist", help="交付目录的父路径，默认为 dist")
    parser.add_argument("--configure-release", help="为已交付版本生成现场实际 Compose 配置，不构建镜像")
    parser.add_argument("--configuration", help="已核实的私有现场 JSON 配置，禁止使用占位值")
    arguments = parser.parse_args()
    if arguments.configure_release:
        if not arguments.configuration or arguments.version:
            parser.error("现场配置生成必须提供 --configuration，且不能同时指定 --version")
        result = configure_release(arguments.configure_release, arguments.configuration)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if arguments.configuration or not arguments.version:
        parser.error("构建必须指定 --version；--configuration 仅用于 --configure-release")
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[a-zA-Z0-9][a-zA-Z0-9.-]*)?", arguments.version):
        parser.error("版本必须使用 1.0.0 或 1.0.0-名称 格式")

    root = Path(__file__).resolve().parent
    delivery_tools = {"build_artifact.py", "offline_image.py"}
    source_names = (
        "MY.py", "NewsApp.py", "ConfigManager.py", "CollectLinks.py", "CollectDetail.py",
        "WeChatContentExtractor.py", "ExternalContentExtractor.py", "ImprovedPDFGenerator.py",
        "SqlClient.py", "ArchiveInitializer.py",
    )
    sources = sorted(root / name for name in source_names)
    if any(not path.is_file() for path in sources):
        raise SystemExit("正式运行模块不完整，不能构建制品")
    inputs = sources + [
        root / "build_artifact.py", root / "offline_image.py", root / "requirements.txt", root / "README.md",
        root / "dockerfile/news/Dockerfile",
        root / "dockerfile/news/.dockerignore", root / "dockerfile/news/news.env.example",
        root / "dockerfile/news/gai.conf",
        root / "dockerfile/news/database/mysql/IKW1LN.sql",
    ]
    # 现场网络清单仅在本地提供时随包交付，公共源码构建不依赖现场资料。
    network_access = root / "NETWORK-ACCESS.txt"
    if network_access.is_file():
        inputs.append(network_access)
    # 只交付本次已授权的 SQL 文件，不执行脚本，不包含其他现场历史迁移或占位 Compose。
    snapshot = {path.relative_to(root).as_posix(): path.read_bytes() for path in inputs}
    for source in sources:
        compile(snapshot[source.name], source.name, "exec")

    fingerprint = hashlib.sha256()
    for name, data in sorted(snapshot.items()):
        fingerprint.update(name.encode("utf-8") + b"\0" + data + b"\0")
    source_hash = fingerprint.hexdigest()
    commit = git_value(root, "rev-parse", "HEAD")
    branch = git_value(root, "branch", "--show-current") or "detached"
    dirty = bool(git_value(root, "status", "--porcelain", "--untracked-files=normal"))
    version = f"{arguments.version}-g{commit[:12]}"
    if dirty:
        version += f"-dirty-{source_hash[:12]}"
    # Docker 标签最多 128 个字符，制品名、内部版本和容器名共用该实际版本。
    if len(version) > 120:
        parser.error("版本名称过长，不能生成一致的 Docker 标签")

    manifest = {
        "version": version,
        "requested_version": arguments.version,
        "git_branch": branch,
        "git_commit": commit,
        "git_dirty": dirty,
        "source_sha256": source_hash,
        "python_minimum": "3.12",
        "entrypoint": "MY.py",
        "external_configuration": True,
        "deployment_configuration_required": True,
        "sources": {source.name: sha256(snapshot[source.name]) for source in sources},
        "build_inputs": {name: sha256(data) for name, data in sorted(snapshot.items())},
    }
    output_root = Path(arguments.output).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    target = output_root / version
    deployment_archive = output_root / f"news-{version}-docker.zip"
    archive_checksum = deployment_archive.with_suffix(".zip.sha256")
    if target.exists() or deployment_archive.exists() or archive_checksum.exists():
        raise SystemExit(f"交付目录已存在，保留原制品不覆盖：{target}")
    temporary = Path(tempfile.mkdtemp(prefix=".news-build-", dir=output_root))
    if temporary.resolve().parent != output_root or target.resolve().parent != output_root:
        raise SystemExit("构建临时目录或发布目录超出交付目录，已停止操作")
    temporary_archive = output_root / (temporary.name + ".zip")
    archive_hash = None
    try:
        module_directory = temporary / "dockerfile/news"
        module_directory.mkdir(parents=True)
        artifact_name = f"news-{version}.pyz"
        artifact = module_directory / artifact_name
        with artifact.open("wb") as output:
            output.write(b"#!/usr/bin/env python3\n")
            with zipfile.ZipFile(output, "w") as package:
                write_zip_entry(package, "__main__.py", ENTRYPOINT.encode("utf-8"))
                write_zip_entry(package, "_news_build.json", json.dumps(
                    manifest, ensure_ascii=False, sort_keys=True, indent=2
                ).encode("utf-8"))
                for source in sources:
                    write_zip_entry(package, source.name, snapshot[source.name])
        artifact_hash = sha256(artifact.read_bytes())
        with zipfile.ZipFile(artifact) as package:
            if package.testzip() is not None:
                raise SystemExit("制品压缩内容校验失败")
            internal = json.loads(package.read("_news_build.json").decode("utf-8"))
            if internal != manifest:
                raise SystemExit("制品内部版本清单不一致")
        completed = subprocess.check_output(
            [os.sys.executable, str(artifact), "--version"],
            encoding="utf-8", env={key: value for key, value in os.environ.items()
                                   if key not in {"NEWS_VERSION", "NEWS_ARTIFACT_SHA256", "NEWS_SOURCE_SHA256"}}
        ).strip()
        if completed != version:
            raise SystemExit("制品可执行版本校验失败")

        for name in ("Dockerfile", ".dockerignore", "gai.conf"):
            (module_directory / name).write_bytes(snapshot[f"dockerfile/news/{name}"])
        (module_directory / "requirements.txt").write_bytes(snapshot["requirements.txt"])
        for name in delivery_tools:
            (temporary / name).write_bytes(snapshot[name])
        (temporary / "README.md").write_bytes(snapshot["README.md"])
        if "NETWORK-ACCESS.txt" in snapshot:
            (temporary / "NETWORK-ACCESS.txt").write_bytes(snapshot["NETWORK-ACCESS.txt"])
        database_path = "dockerfile/news/database/mysql/IKW1LN.sql"
        (temporary / database_path).parent.mkdir(parents=True, exist_ok=True)
        (temporary / database_path).write_bytes(snapshot[database_path])
        example = snapshot["dockerfile/news/news.env.example"].decode("utf-8")
        example = example.replace("__BUILD_VERSION__", version)
        example = example.replace("__ARTIFACT_SHA256__", artifact_hash)
        example = example.replace("__SOURCE_SHA256__", source_hash)
        (module_directory / "news.env.example").write_text(example, encoding="utf-8", newline="\n")
        (temporary / ".env.example").write_text(example, encoding="utf-8", newline="\n")
        (module_directory / "SHA256SUMS").write_text(
            f"{artifact_hash}  {artifact_name}\n", encoding="ascii", newline="\n"
        )
        manifest["artifact_filename"] = artifact_name
        manifest["artifact_sha256"] = artifact_hash
        (temporary / "BUILD-MANIFEST.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8", newline="\n"
        )
        for name, data in snapshot.items():
            current = root / name
            if current.read_bytes() != data:
                raise SystemExit(f"构建期间源码发生变化，请重新构建：{name}")
        with zipfile.ZipFile(temporary_archive, "w") as package:
            for resource in sorted(temporary.rglob("*")):
                if resource.is_file():
                    write_zip_entry(package, version + "/" + resource.relative_to(temporary).as_posix(),
                                    resource.read_bytes())
        with zipfile.ZipFile(temporary_archive) as package:
            if package.testzip() is not None:
                raise SystemExit("部署压缩包内容校验失败")
        archive_hash = sha256(temporary_archive.read_bytes())
        temporary.rename(target)
        temporary_archive.rename(deployment_archive)
        archive_checksum.write_text(
            f"{archive_hash}  {deployment_archive.name}\n", encoding="ascii", newline="\n"
        )
    except BaseException:
        if (temporary.exists() and temporary.resolve().parent == output_root
                and temporary.name.startswith(".news-build-")):
            shutil.rmtree(temporary)
        if temporary_archive.exists() and temporary_archive.resolve().parent == output_root:
            temporary_archive.unlink()
        raise
    print(json.dumps({"directory": str(target), "version": version,
                      "artifact_sha256": artifact_hash, "source_sha256": source_hash,
                      "deployment_archive": str(deployment_archive),
                      "deployment_archive_sha256": archive_hash,
                      "git_dirty": dirty}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
