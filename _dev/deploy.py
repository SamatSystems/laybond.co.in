#!/usr/bin/env python3
"""Deploy laybond.co.in over FTPS (DirectAdmin).

The FTP account's root is public_html. Credentials come from .deploy.env
(FTP_HOST, FTP_USER, FTP_PASS), which is git-ignored.

  python3 _dev/deploy.py backup     download the live public_html to _backups/<timestamp>/
  python3 _dev/deploy.py package    build _backups/site.zip from the local site
  python3 _dev/deploy.py deploy     package, upload zip + one-time extractor, run it over HTTPS
  python3 _dev/deploy.py rm NAME..  delete files/folders in public_html (e.g. leftovers)

The extractor is protected by a random key, extracts the zip into public_html,
then deletes the zip and itself.
"""
import ftplib, io, os, secrets, ssl, sys, time, urllib.request, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_URL = "https://laybond.co.in"
BACKUPS = os.path.join(ROOT, "_backups")

# What goes online (everything else, e.g. _dev/, *.md, .deploy.env, stays local)
INCLUDE_FILES = [".htaccess", "contact.php", "robots.txt", "sitemap.xml"]
INCLUDE_DIRS = ["assets"]
SKIP_NAMES = {".DS_Store"}


def env():
    vals = {}
    with open(os.path.join(ROOT, ".deploy.env")) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def connect():
    e = env()
    ftp = ftplib.FTP_TLS(e["FTP_HOST"], timeout=60, context=ssl.create_default_context())
    ftp.login(e["FTP_USER"], e["FTP_PASS"])
    ftp.prot_p()
    return ftp


def is_dir(ftp, name):
    here = ftp.pwd()
    try:
        ftp.cwd(name)
        ftp.cwd(here)
        return True
    except ftplib.error_perm:
        return False


def listdir(ftp):
    names = []
    ftp.retrlines("LIST -a", names.append)
    out = []
    for line in names:
        parts = line.split(None, 8)
        if len(parts) == 9 and parts[8] not in (".", ".."):
            out.append((parts[8], line.startswith("d")))
    return out


class Session:
    """FTP connection that reconnects and retries when the host stalls."""
    def __init__(self, tries=4):
        self.tries, self.ftp = tries, None

    def run(self, fn):
        for attempt in range(1, self.tries + 1):
            try:
                if self.ftp is None:
                    self.ftp = connect()
                return fn(self.ftp)
            except (OSError, EOFError, ftplib.error_temp, ftplib.error_reply) as e:
                try:
                    self.ftp.close()
                except Exception:
                    pass
                self.ftp = None
                if attempt == self.tries:
                    raise
                print(f"  connection problem ({e.__class__.__name__}), retrying in {5 * attempt}s...")
                time.sleep(5 * attempt)

    def quit(self):
        if self.ftp:
            try:
                self.ftp.quit()
            except Exception:
                pass


def download_tree(s, remote, local):
    os.makedirs(local, exist_ok=True)
    count = 0
    entries = s.run(lambda f: (f.cwd("/" + remote), listdir(f))[1])
    for name, d in entries:
        rpath = f"{remote}/{name}" if remote else name
        if d:
            count += download_tree(s, rpath, os.path.join(local, name))
        else:
            target = os.path.join(local, name)
            def get(f, rpath=rpath, target=target):
                with open(target, "wb") as out:
                    f.retrbinary("RETR /" + rpath, out.write)
            s.run(get)
            count += 1
    return count


def backup():
    dest = os.path.join(BACKUPS, time.strftime("live-%Y%m%d-%H%M%S"))
    s = Session()
    n = download_tree(s, "", dest)
    s.quit()
    print(f"backed up {n} files to {dest}")
    return dest


def package():
    os.makedirs(BACKUPS, exist_ok=True)
    path = os.path.join(BACKUPS, "site.zip")
    files = sorted(f for f in os.listdir(ROOT) if f.endswith(".html")) + INCLUDE_FILES
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(os.path.join(ROOT, f), f)
        for d in INCLUDE_DIRS:
            for base, dirs, names in os.walk(os.path.join(ROOT, d)):
                dirs[:] = [x for x in dirs if x not in SKIP_NAMES]
                for n in names:
                    if n in SKIP_NAMES:
                        continue
                    full = os.path.join(base, n)
                    z.write(full, os.path.relpath(full, ROOT))
        count = len(z.namelist())
    print(f"packaged {count} files, {os.path.getsize(path) / 1e6:.1f} MB -> {path}")
    return path


EXTRACTOR = r"""<?php
// One-time deploy extractor. Deletes itself after running.
if (!isset($_GET['k']) || !hash_equals('%KEY%', $_GET['k'])) { http_response_code(404); exit; }
header('Content-Type: text/plain');
$zip = __DIR__ . '/%ZIP%';
$z = new ZipArchive();
if ($z->open($zip) !== true) { echo "ERROR: cannot open zip\n"; @unlink(__FILE__); exit; }
$n = $z->numFiles;
$ok = $z->extractTo(__DIR__);
$z->close();
@unlink($zip);
@unlink(__FILE__);
echo $ok ? "OK: extracted $n files\n" : "ERROR: extract failed\n";
"""


def deploy():
    zpath = package()
    key = secrets.token_hex(24)
    tag = secrets.token_hex(6)
    zname, pname = f"deploy-{tag}.zip", f"deploy-{tag}.php"
    php = EXTRACTOR.replace("%KEY%", key).replace("%ZIP%", zname).encode()
    ftp = connect()
    with open(zpath, "rb") as f:
        ftp.storbinary("STOR " + zname, f)
    ftp.storbinary("STOR " + pname, io.BytesIO(php))
    print(f"uploaded {zname} and extractor")
    try:
        with urllib.request.urlopen(f"{SITE_URL}/{pname}?k={key}", timeout=120) as r:
            result = r.read().decode(errors="replace").strip()
    except Exception as e:  # make sure nothing is left behind
        result = f"ERROR calling extractor: {e}"
    print(result)
    # Clean up in case the extractor failed before deleting itself
    for n in (zname, pname):
        try:
            ftp.delete(n)
        except ftplib.error_perm:
            pass
    ftp.quit()
    if not result.startswith("OK"):
        sys.exit(1)


def rm_tree(ftp, name):
    if is_dir(ftp, name):
        ftp.cwd(name)
        for n, d in listdir(ftp):
            rm_tree(ftp, n)
        ftp.cwd("..")
        ftp.rmd(name)
    else:
        ftp.delete(name)


def rm(names):
    ftp = connect()
    for n in names:
        rm_tree(ftp, n)
        print("deleted", n)
    ftp.quit()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "backup":
        backup()
    elif cmd == "package":
        package()
    elif cmd == "deploy":
        deploy()
    elif cmd == "rm" and len(sys.argv) > 2:
        rm(sys.argv[2:])
    else:
        print(__doc__)
        sys.exit(2)
