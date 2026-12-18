"""Build a private per-user installer. Run from the project root under Windows."""
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
HERE = ROOT / "windows"
VERSION = "2.0.0"
BUILD = ROOT / "tools" / "windows-app" / VERSION
BUILD.mkdir(parents=True, exist_ok=True)
OUT = ROOT / "output"
OUT.mkdir(exist_ok=True)
NAME = "KuailvHelper"
APP = BUILD / "dist" / NAME
RES = APP / "_internal"
NODE = Path(shutil.which("node.exe"))
ICON = BUILD / "app.ico"


def icon():
    im = Image.new("RGBA", (256, 256))
    p = ImageDraw.Draw(im)
    p.rounded_rectangle((4, 4, 252, 252), radius=61, fill="#0b493c")
    lime = "#d3f58b"
    def line(points, w=14):
        p.line(points, fill=lime, width=w, joint="curve")
        for x, y in [points[0], points[-1]]:
            r=w//2
            p.ellipse((x-r, y-r, x+r, y+r), fill=lime)
    line([(43, 104), (213, 104)])
    line([(52, 106), (70, 192), (186, 192), (204, 106)])
    line([(81, 114), (110, 59)])
    line([(175, 114), (146, 59)])
    line([(111, 138), (111, 155)], 12)
    line([(145, 138), (145, 155)], 12)
    im.save(ICON, sizes=[(x, x) for x in (16, 24, 32, 48, 64, 128, 256)])


def freeze():
    icon()
    version = BUILD / "version.txt"
    version.write_text(f"""VSVersionInfo(ffi=FixedFileInfo(filevers=(2,0,0,0),prodvers=(2,0,0,0),
    mask=0x3f,flags=0,OS=0x40004,fileType=1,subtype=0,date=(0,0)),
    kids=[StringFileInfo([StringTable('080404B0',[
      StringStruct('FileDescription','快驴采购助手'),StringStruct('ProductName','快驴采购助手'),
      StringStruct('FileVersion','{VERSION}'),StringStruct('ProductVersion','{VERSION}'),
      StringStruct('OriginalFilename','KuailvHelper.exe')])]),
      VarFileInfo([VarStruct('Translation',[2052,1200])])])""", encoding="utf-8")
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--windowed",
        "--onedir", "--noupx", "--name", NAME, "--log-level", "WARN",
        "--specpath", BUILD, "--workpath", BUILD/"work", "--distpath", BUILD/"dist",
        "--paths", ROOT, "--icon", ICON, "--version-file", version,
        "--exclude-module", "tkinter", "--exclude-module", "pytest",
        "--hidden-import", "pystray._win32", "--hidden-import", "adbutils.binaries",
        "--copy-metadata", "uiautomator2", "--copy-metadata", "adbutils",
        "--collect-data", "certifi", HERE/"desktop.py"], check=True)


def stage():
    # Explicit allow list. Do not copy the repository, browser profile, or user database.
    files = ["edi.cjs", "portal.cjs", "shipment.cjs", "supplier-login.cjs", "extract.cjs",
             "rehearsal.cjs", "home.html", "procurement-ui.js", "rehearsal.html"]
    for name in files:
        shutil.copy2(ROOT/name, RES/name)
    prompts=RES/"purchase"/"agent"/"prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    for source in (ROOT/"purchase"/"agent"/"prompts").glob("*.md"):
        shutil.copy2(source,prompts/source.name)
    shutil.copy2(ICON, RES/ICON.name)
    shutil.copy2(NODE, RES/"node.exe")
    for package in ("playwright", "playwright-core"):
        shutil.copytree(ROOT/"node_modules"/package, RES/"node_modules"/package, dirs_exist_ok=True)
    for rel in ("purchase/read-screen.ps1", "uiautomator2/assets/u2.apk", "adbutils/binaries/adb.exe",
                "adbutils/binaries/AdbWinApi.dll", "adbutils/binaries/AdbWinUsbApi.dll"):
        target=RES/rel
        target.parent.mkdir(parents=True, exist_ok=True)
        source=ROOT if rel.startswith("purchase") else Path(sys.prefix)/"Lib"/"site-packages"
        shutil.copy2(source/rel, target)
    dest=RES/"defaults"
    dest.mkdir(exist_ok=True)
    for filename, fields in [("addresses.json",{"app","address"}), ("stores.json",{"organization","warehouse","app"})]:
        data=json.loads((ROOT/"private"/filename).read_text("utf-8-sig"))
        if not data or not all(set(row)==fields for row in data):
            raise ValueError("Unexpected store data")
        (dest/filename).write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
    licenses=RES/"licenses"
    licenses.mkdir(exist_ok=True)
    shutil.copy2(Path(sys.prefix)/"LICENSE_PYTHON.txt", licenses/"Python.txt")
    version = subprocess.check_output([NODE, "--version"],text=True).strip()
    license_path = ROOT/"tools"/f"node-{version}-LICENSE.txt"
    if not license_path.exists():
        with urlopen(f"https://raw.githubusercontent.com/nodejs/node/{version}/LICENSE",timeout=30) as response:
            license_path.write_bytes(response.read())
    shutil.copy2(license_path,licenses/"Node.txt")
    for package in ("openpyxl","et_xmlfile","lxml","pillow","adbutils","uiautomator2","pystray",
                    "requests","six","urllib3","certifi","charset-normalizer","idna","retry2",
                    "deprecation","decorator","packaging","click"):
        dep=metadata.distribution(package)
        for f in dep.files or []:
            if f.name.lower().startswith(("license","copying","notice")):
                shutil.copy2(dep.locate_file(f),licenses/(package+"-"+f.name))


def installer():
    nsis = shutil.which("makensis") or os.environ.get("MAKENSIS")
    if not nsis:
        nsis=next((Path(os.environ["LOCALAPPDATA"])/"electron-builder/Cache/nsis").glob("nsis-*/Bin/makensis.exe"))
    paths = sorted(APP.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    commands = []
    for path in paths:
        entry=str(path.relative_to(APP)).replace("$","$$")
        op="RMDir" if path.is_dir() else "Delete"
        commands.append(f'{op} "$INSTDIR\\{entry}"')
    (BUILD/"uninstall.nsh").write_text("\n".join(commands), encoding="utf-8-sig")
    target=OUT/f"KuailvHelper-{VERSION}-Setup-x64.exe"
    with tempfile.TemporaryDirectory(prefix="bundle-",dir=BUILD) as temp:
        options=[]
        if "--with-login-transfer" in sys.argv:
            subprocess.run([NODE, HERE/"login-transfer.cjs", "pack", temp],check=True)
            options.append(f"/DTRANSFER={temp}")
        subprocess.run([nsis,"/V2","/INPUTCHARSET","UTF8",f"/DOUT={target}",
                        f"/DAPP={APP}",f"/DBUILD={BUILD}",f"/DVERSION={VERSION}",
                        *options, HERE/"setup.nsi"],check=True)
    print(target, target.stat().st_size)


if __name__ == "__main__":
    if "--installer-only" not in sys.argv:
        if "--stage-only" not in sys.argv:
            freeze()
        stage()
    if "--skip-installer" not in sys.argv:
        installer()
