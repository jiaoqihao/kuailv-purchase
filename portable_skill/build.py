"""Build the Windows x64 skill bundle from explicit runtime sources, with no local business data."""

import importlib.metadata as metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

import adbutils
import uiautomator2

ROOT=Path(__file__).resolve().parents[1]
TOOL=ROOT/"tools"/"skill-build"
OUT=ROOT/"output"
NAME="kuailv-direct-purchase"
EXE="KuailvSkill"
NODE_ASSETS=("edi.cjs","portal.cjs","shipment.cjs","supplier-login.cjs","extract.cjs","rehearsal.cjs","rehearsal.html")


def copy(source,dest):
    dest.parent.mkdir(parents=True,exist_ok=True)
    shutil.copy2(source,dest)


def build_runtime(dest):
    # A Conda venv can inherit the base environment's DLL search order. pyexpat and
    # SQLite must use the DLLs that match the interpreter used by PyInstaller.
    native=Path(sys.base_prefix)/"Library"/"bin"
    env=os.environ.copy()
    if native.is_dir():
        env["PATH"]=str(native)+os.pathsep+env.get("PATH","")
    subprocess.run([sys.executable,"-m","PyInstaller","--noconfirm","--onedir","--console","--noupx",
                    "--name",EXE,"--log-level","WARN","--specpath",str(TOOL),"--workpath",str(TOOL/"work"),
                    "--distpath",str(TOOL/"dist"),"--paths",str(ROOT),"--exclude-module","tkinter",
                    "--exclude-module","pytest","--exclude-module","IPython","--exclude-module","pandas",
                    "--exclude-module","numpy","--hidden-import","adbutils.binaries",
                    "--copy-metadata","uiautomator2","--copy-metadata","adbutils","--collect-data","certifi",
                    str(ROOT/"portable_skill"/"entry.py")],cwd=ROOT,env=env,check=True)
    shutil.copytree(TOOL/"dist"/EXE,dest)
    resources=dest/"_internal"
    if (native/"libexpat.dll").is_file() and (resources/"libexpat.dll").is_file():
        copy(native/"libexpat.dll",resources/"libexpat.dll")
    for filename in NODE_ASSETS:
        copy(ROOT/filename,resources/filename)
    node=Path(shutil.which("node.exe") or shutil.which("node") or "node.exe")
    copy(node,resources/"node.exe")
    version=subprocess.check_output([node,"--version"],text=True).strip()
    license_path=ROOT/"tools"/f"node-{version}-LICENSE.txt"
    if not license_path.exists():
        from urllib.request import urlopen
        with urlopen(f"https://raw.githubusercontent.com/nodejs/node/{version}/LICENSE",timeout=35) as resp:
            license_path.write_bytes(resp.read())
    copy(license_path,resources/"licenses"/"Node.txt")
    python_licenses=[Path(sys.base_prefix)/"LICENSE_PYTHON.txt",Path(sys.base_prefix)/"LICENSE.txt"]
    copy(next(f for f in python_licenses if f.is_file()),resources/"licenses"/"Python.txt")
    for name in ("playwright","playwright-core"):
        shutil.copytree(ROOT/"node_modules"/name,resources/"node_modules"/name)
    browsers=json.loads((ROOT/"node_modules"/"playwright-core"/"browsers.json").read_text("utf-8"))["browsers"]
    browser_path=TOOL/"browsers"
    shell=next(v for v in browsers if v["name"]=="chromium-headless-shell")
    shell_name="chromium_headless_shell-"+shell["revision"]
    if not (browser_path/shell_name).is_dir():
        subprocess.run([node,ROOT/"node_modules"/"playwright"/"cli.js","install","chromium","--only-shell"],cwd=ROOT,
                       env=dict(os.environ,PLAYWRIGHT_BROWSERS_PATH=str(browser_path)),check=True)
    for folder in browser_path.iterdir():
        if folder.name==shell_name or folder.name.startswith(("ffmpeg-","winldd-")):
            shutil.copytree(folder,resources/"browsers"/folder.name)
    adb=Path(adbutils.__file__).parent/"binaries"
    for filename in ("adb.exe","AdbWinApi.dll","AdbWinUsbApi.dll"):
        copy(adb/filename,resources/"adbutils"/"binaries"/filename)
    copy(Path(uiautomator2.__file__).parent/"assets"/"u2.apk",resources/"uiautomator2"/"assets"/"u2.apk")
    copy(ROOT/"purchase"/"read-screen.ps1",resources/"purchase"/"read-screen.ps1")
    for prompt in (ROOT/"purchase"/"agent"/"prompts").glob("*.md"):
        copy(prompt,resources/"purchase"/"agent"/"prompts"/prompt.name)
    for package in ("PyInstaller","openpyxl","et_xmlfile","pillow","adbutils","uiautomator2","requests","urllib3",
                    "certifi","charset-normalizer","idna","retry2","deprecation","decorator","packaging","click"):
        try:
            dep=metadata.distribution(package)
        except metadata.PackageNotFoundError:
            continue
        for record in dep.files or []:
            if record.name.lower().startswith(("license","copying","notice")) and dep.locate_file(record).is_file():
                copy(dep.locate_file(record),resources/"licenses"/package/record.name)


def sources(stage):
    root=stage/"scripts"/"source"
    ignore=shutil.ignore_patterns("__pycache__","*.pyc")
    shutil.copytree(ROOT/"purchase",root/"purchase",ignore=ignore)
    for filename in ("__init__.py","entry.py","phone.py","cart.py","buy.py","settle.py"):
        copy(ROOT/"portable_skill"/filename,root/"portable_skill"/filename)
    for filename in ("requirements.txt","package.json",*NODE_ASSETS):
        copy(ROOT/filename,root/filename)


def main():
    OUT.mkdir(exist_ok=True)
    TOOL.mkdir(parents=True,exist_ok=True)
    target=OUT/f"{NAME}-windows-x64.zip"
    with TemporaryDirectory(prefix="bundle-",dir=TOOL) as tmp:
        stage=Path(tmp)/NAME
        script=stage/"scripts"
        build_runtime(script/"runtime")
        for filename in ("SKILL.md","安装技能.cmd"):
            copy(ROOT/"portable_skill"/filename,stage/filename)
        copy(ROOT/"portable_skill"/"install.ps1",script/"install.ps1")
        for ref in (ROOT/"portable_skill"/"references").glob("*.md"):
            copy(ref,stage/"references"/ref.name)
        sources(stage)
        temporary=Path(tmp)/target.name
        with ZipFile(temporary,"w",ZIP_DEFLATED,compresslevel=5,allowZip64=True) as z:
            for file in sorted(stage.rglob("*")):
                if file.is_file():
                    z.write(file,Path(NAME)/file.relative_to(stage))
        temporary.replace(target)
    print(target, target.stat().st_size,flush=True)


if __name__=="__main__":
    main()
