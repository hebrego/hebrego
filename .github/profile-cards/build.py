"""Build public SVG cards without writing any repository data or credentials.

The languages card visits only non-fork repos owned by TARGET, both public
and private. It classifies default-branch tracked file names
with a pinned Linguist dictionary; it never retrieves private file contents.
The Stats Extended score uses the same metrics, formula and grade cutoffs.
"""
import collections
import datetime
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler

TARGET = "hebrego"
PUBLIC_PROFILE = "hebrego/hebrego"
LINGUIST_URL = "https://raw.githubusercontent.com/github-linguist/linguist/v9.7.0/lib/linguist/languages.yml"
LINGUIST_BLOB = "5b18d2c97bf5cf6b102eac651e50f1b9bdc793dd"
EXCLUDED = frozenset(
    ("exe dll msi msp sys so dylib pyc wasm txt text md markdown mdown mkdn mdx "
     "jpg jpeg jpe jfif png apng bmp dib tiff tif gif svg svgz ico icns webp avif "
     "heic heif hif jxl jp2 j2k jpf jpx jpm mj2 jxr wdp hdp psd psb xcf kra "
     "dng raw cr2 cr3 crw nef nrw arw sr2 orf raf rw2 pef srw "
     "pbm pgm ppm pnm pam pcd exr hdr pic tga targa webm mpo qoi tpic "
     "dds ktx ktx2 xpm xbm emf wmf eps ai pdf fritzing").split()
)
DIR_SKIP = {"node_modules", "vendor", "bower_components", "__pycache__", ".git"}
TIE = {".h": "C", ".m": "Objective-C", ".v": "Verilog", ".rs": "Rust",
       ".go": "Go", ".cs": "C#", ".ts": "TypeScript", ".tsx": "TypeScript",
       ".html": "HTML", ".js": "JavaScript", ".inc": "PHP", ".pl": "Perl"}
GRADES = tuple(zip((1, 12.5, 25, 37.5, 50, 62.5, 75, 87.5, 100),
                   ("S", "A+", "A", "A−", "B+", "B", "B−", "C+", "C")))


class NoRedirect(HTTPRedirectHandler):
    # Do not forward the bearer header to redirected URLs.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPEN = build_opener(NoRedirect)


def api(token, route, params=None, query=None):
    hdr = {"Accept": "application/vnd.github+json",
           "Authorization": "Bearer " + token,
           "X-GitHub-Api-Version": "2022-11-28"}
    payload = None
    if query:
        hdr["Content-Type"] = "application/json"
        payload = json.dumps(query).encode()
    req = Request("https://api.github.com" + route +
                  (("?" + urlencode(params)) if params else ""), data=payload, headers=hdr)
    try:
        with OPEN.open(req, timeout=35) as res:
            return json.load(res)
    except HTTPError as exc:
        if exc.code == 409 and route.endswith("/commits"):
            return []
        raise RuntimeError("GitHub API request failed (HTTP %d)." % exc.code) from None


def repositories(token):
    result = []
    for page in range(1, 101):
        data = api(token, "/user/repos", {"affiliation": "owner", "visibility": "all",
                                        "per_page": 100, "page": page})
        result += [p for p in data if p["owner"]["login"].lower() == TARGET]
        if len(data) < 100:
            return result
    raise RuntimeError("Repository pagination limit reached.")


def linguist():
    with OPEN.open(LINGUIST_URL, timeout=35) as res:
        raw = res.read(1_000_000)
    if hashlib.sha1(("blob %d\0" % len(raw)).encode() + raw).hexdigest() != LINGUIST_BLOB:
        raise RuntimeError("Linguist dictionary checksum mismatch.")
    # Ruby's standard library parses the data only, with arbitrary objects disabled.
    code = "puts JSON.generate(YAML.safe_load(STDIN.read, aliases: false))"
    return json.loads(subprocess.check_output(["ruby", "-ryaml", "-rjson", "-e", code], input=raw))


def file_maps(defs):
    extensions, filenames = collections.defaultdict(set), collections.defaultdict(set)
    for name, meta in defs.items():
        if meta.get("type") not in ("programming", "markup"):
            continue
        lang = meta.get("group", name)
        for suffix in meta.get("extensions", []):
            extensions[suffix.lower()].add(lang)
        for filename in meta.get("filenames", []):
            filenames[filename.lower()].add(lang)
    return extensions, filenames


def classify(path, own_profile, maps, repo_language):
    f = PurePosixPath(path.lower())
    if f.suffix.lstrip(".") in EXCLUDED or any(x in DIR_SKIP for x in f.parts[:-1]):
        return None
    if own_profile and (path.startswith(".github/profile-cards/") or
                        path == ".github/workflows/profile-cards.yml"):
        return None
    if f.name.endswith((".min.js", ".min.css", ".js.map")):
        return None
    extensions, filenames = maps
    options = filenames.get(f.name)
    key = f.suffix
    if not options:
        for i, char in enumerate(f.name):
            if char == "." and f.name[i:] in extensions:
                key = f.name[i:]
                options = extensions[key]
                break
    if not options:
        return None
    if len(options) == 1:
        return next(iter(options))
    # Prefer repository's predominant candidate for ambiguous extensions.
    if repo_language in options:
        return repo_language
    return TIE.get(key) if TIE.get(key) in options else None


def blobs(token, base, tree):
    data = api(token, base + "/git/trees/" + quote(tree, safe=""), {"recursive": "1"})
    if not data["truncated"]:
        yield from (p for p in data["tree"] if p["type"] == "blob")
        return
    # Fallback for repositories larger than GitHub's recursive tree limit.
    queue = [(tree, "")]
    while queue:
        sha, prefix = queue.pop()
        data = api(token, base + "/git/trees/" + quote(sha, safe=""))
        if data["truncated"]:
            raise RuntimeError("A repository directory exceeds the API tree limit.")
        for item in data["tree"]:
            path = prefix + item["path"]
            if item["type"] == "tree":
                if item["path"].lower() not in DIR_SKIP:
                    queue.append((item["sha"], path + "/"))
            elif item["type"] == "blob":
                yield {**item, "path": path}


def language_sizes(token, repos, defs):
    maps = file_maps(defs)
    tally = collections.Counter()
    for r in repos:
        if r["fork"]:
            continue
        base = "/repos/" + r["full_name"]
        # The default branch name is immutable for this run's tree fetch once
        # resolved to its SHA. Empty repositories have no commit to inspect.
        heads = api(token, base + "/commits", {"sha": r["default_branch"], "per_page": 1})
        if not heads:
            continue
        tree = heads[0]["commit"]["tree"]["sha"]
        for p in blobs(token, base, tree):
            if p["mode"] not in ("100644", "100755"):
                continue
            lang = classify(p["path"], r["full_name"].lower() == PUBLIC_PROFILE,
                            maps, r["language"])
            if lang:
                tally[lang] += p["size"]
    return tally


def score(c, p, i, r, s, f):
    ecdf = lambda x: 1 - 2 ** (-x)
    lcdf = lambda x: x / (1 + x)
    value = 100 * (1 - (2*ecdf(c/1000) + 3*ecdf(p/50) + ecdf(i/25) +
                        ecdf(r/2) + 4*lcdf(s/50) + lcdf(f/10)) / 12)
    return value, next(letter for cap, letter in GRADES if value <= cap)


STATS_QUERY = """
query($login: String!) {
  viewer { login }
  user(login: $login) {
    login
    followers { totalCount }
    pullRequests { totalCount }
    openIssues: issues(states: OPEN) { totalCount }
    closedIssues: issues(states: CLOSED) { totalCount }
    contributionsCollection { totalPullRequestReviewContributions }
  }
}
"""


def commit_search(token, q):
    data = api(token, "/search/commits", {"q": q, "per_page": 1})
    if data.get("incomplete_results"):
        raise RuntimeError("GitHub returned an incomplete commit count. Keeping previous cards.")
    return data["total_count"]


def rank_counts(token, repos):
    data = api(token, "/graphql", query={"query": STATS_QUERY, "variables": {"login": TARGET}})
    if data.get("errors") or not data.get("data"):
        raise RuntimeError("GitHub rejected the aggregate stats query. Check read permissions.")
    who = data["data"]["viewer"]["login"]
    u = data["data"]["user"]
    if who.lower() != TARGET or u["login"].lower() != TARGET:
        raise RuntimeError("Use a fine-grained read token owned by the profile owner.")
    query = "author:" + TARGET
    commits = commit_search(token, query)
    private = commit_search(token, query + " is:private")
    # A conservative spot check that authenticated search sees a private
    # authored commit. Do not expose names or per-repo counts on failures.
    checked = False
    for repo in sorted((r for r in repos if r["private"] and not r["fork"]),
                       key=lambda r: r.get("pushed_at") or "", reverse=True)[:5]:
        if api(token, "/repos/" + repo["full_name"] + "/commits",
               {"author": TARGET, "per_page": 1}):
            checked = True
            break
    if checked and private == 0:
        raise RuntimeError("Commit search did not include a known private contribution.")
    values = (commits, u["pullRequests"]["totalCount"],
              u["openIssues"]["totalCount"] + u["closedIssues"]["totalCount"],
              u["contributionsCollection"]["totalPullRequestReviewContributions"],
              sum(r["stargazers_count"] for r in repos), u["followers"]["totalCount"])
    return values


W = 445
INK, DIM, ACCENT, BG, BORDER = "#f5e5cd", "#ccb690", "#ffcf57", "#171415", "#594729"


def txt(x, y, value, size=14, fill=INK, weight=400, anchor="start"):
    return (f'<text x="{x}" y="{y}" fill="{fill}" font-size="{size}" '
            f'font-weight="{weight}" text-anchor="{anchor}">{html.escape(str(value))}</text>')


def rect(x, y, w, h, color, rx=0):
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{color}" rx="{rx}"/>'


def svg(path, title, height, content):
    label = html.escape(title, quote=True)
    source = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{height}" '
              f'viewBox="0 0 {W} {height}" role="img" aria-label="{label}">'
              f'<title>{label}</title>'
              f'<rect x=".5" y=".5" width="{W-1}" height="{height-1}" rx="13" '
              f'fill="{BG}" stroke="{BORDER}"/>'
              '<g font-family="system-ui,Segoe UI,sans-serif">' + "".join(content) + "</g></svg>")
    path.write_text(source, encoding="utf-8")


def lang_card(path, counts, defs, stamp):
    title = "Most used languages"
    body = [txt(23, 36, title, 20, ACCENT, 700),
            txt(23, 57, "Non-forked repositories · by file size", 12, DIM)]
    picks = sorted(((k, v) for k, v in counts.items() if v > 0), key=lambda i: (-i[1], i[0]))[:10]
    total = sum(counts.values())
    def color(lang):
        c = defs.get(lang, {}).get("color") or ""
        return c if re.fullmatch(r"#[0-9a-fA-F]{6}", c) else "#97856c"
    if not total:
        body.append(txt(23, 100, "No eligible code found", 14, DIM))
    else:
        body.append(rect(23, 76, 399, 9, BORDER))
        x = 23.0
        for name, amount in picks:
            w = 399 * amount / total
            body.append(rect(round(x, 3), 76, round(w, 3), 9, color(name)))
            x += w
        for i, (name, amount) in enumerate(picks):
            row, col = divmod(i, 2)
            x, y = 23 + col*205, 111 + row*24
            body += [rect(x, y-10, 9, 9, color(name), 2),
                     txt(x+16, y, name if len(name) <= 19 else name[:18] + "…", 12),
                     txt(x+190, y, f"{100*amount/total:.2f}%", 12, DIM, 400, "end")]
    end = max(136, 120 + ((len(picks)+1)//2-1)*24 + 23)
    body.append(txt(23, end, f"Public + private repositories · Updated {stamp} UTC", 11, DIM))
    svg(path, title, end+17, body)


def stats_card(path, values, stamp):
    value, letter = score(*values)
    display_score = 100 - value
    title = "GitHub statistics"
    content = [txt(23, 37, title, 20, ACCENT, 700),
               '<circle cx="354" cy="126" r="48" fill="none" stroke="#594729" stroke-width="6"/>',
               '<circle cx="354" cy="126" r="48" fill="none" stroke="#ffcf57" stroke-width="6" '
               f'pathLength="100" stroke-dasharray="{display_score:.2f} 100" stroke-linecap="round" '
               'transform="rotate(-90 354 126)"/>',
               txt(354, 136, letter, 30, ACCENT, 750, "middle"),
               txt(354, 196, f"{display_score:.3f} / 100", 13, DIM, 500, "middle")]
    for i, (name, amount) in enumerate(zip(("Commits", "Pull requests", "Issues", "PR reviews", "Stars earned", "Followers"), values)):
        content += [txt(23, 69+25*i, name, 14), txt(248, 69+25*i, f"{amount:,}", 14, INK, 650, "end")]
    content.append(txt(23, 227, f"Updated {stamp} UTC · Stats Extended scoring", 11, DIM))
    svg(path, title, 245, content)


def self_test():
    import tempfile
    import xml.etree.ElementTree as ET
    value, grade = score(196, 22, 0, 0, 1, 48)
    assert abs(value-83.76101190632171) < 1e-10 and grade == "C+"
    assert score(587, 30, 15, 1, 26, 48)[1] == "B"
    fake = {"Go":{"type":"programming","extensions":[".go"],"color":"#00add8"},
            "Rust":{"type":"programming","extensions":[".rs"],"color":"#dea584"},
            "Bogus":{"type":"programming","extensions":[".exe",".jpg",".bmp",".txt",".md",".svg"]}}
    maps = file_maps(fake)
    for name in ("demo.ExE", "readme.MD", "letter.txt", "photo.jpg", "shot.BMP", "image.svg",
                 "vendor/source.go", ".github/profile-cards/build.py"):
        assert classify(name, True, maps, None) is None
    assert classify("main.Go", False, maps, None) == "Go"
    assert classify("lib.rs", False, maps, None) == "Rust"
    # Public and private originals count; a fork must not even be fetched.
    from unittest.mock import patch
    repos = [
        {"full_name": "hebrego/public", "fork": False, "private": False,
         "default_branch": "main", "language": "Go"},
        {"full_name": "hebrego/private", "fork": False, "private": True,
         "default_branch": "main", "language": "Rust"},
        {"full_name": "hebrego/fork", "fork": True, "private": False,
         "default_branch": "main", "language": "Go"},
    ]
    heads = [{"commit": {"tree": {"sha": "tree"}}}]
    files = [[{"mode": "100644", "path": "main.go", "size": 32}],
             [{"mode": "100644", "path": "lib.rs", "size": 68}]]
    with patch(__name__ + ".api", return_value=heads) as fetch, \
         patch(__name__ + ".blobs", side_effect=files):
        assert language_sizes("offline", repos, fake) == {"Go": 32, "Rust": 68}
        assert [call.args[1] for call in fetch.call_args_list] == [
            "/repos/hebrego/public/commits", "/repos/hebrego/private/commits"]
    with tempfile.TemporaryDirectory() as tmp:
        l, s = Path(tmp)/"l.svg", Path(tmp)/"s.svg"
        lang_card(l, {"Go":32,"Rust":68}, fake, "2026-12-02")
        stats_card(s, (196,22,0,0,1,48), "2026-12-02")
        assert "32.00%" in l.read_text(encoding="utf-8") and "68.00%" in l.read_text(encoding="utf-8")
        card = l.read_text(encoding="utf-8")
        assert "Non-forked repositories" in card and "Public + private repositories" in card
        assert "Go:" not in card and "Rust:" not in card
        stats = s.read_text(encoding="utf-8")
        assert "16.239 / 100" in stats and ">C+</text>" in stats
        assert 'stroke-dasharray="16.24 100"' in stats
        for path in (l,s):
            assert len(ET.parse(path).getroot()) == 3
    print("Profile cards self-test passed: exclusions, weights, thresholds and SVG output.")


def main():
    if sys.argv[1:] == ["--self-test"]:
        self_test()
        return
    token = os.environ.get("PROFILE_STATS_READ_TOKEN", "")
    if not token:
        raise RuntimeError("Required Actions secret PROFILE_STATS_READ_TOKEN is missing.")
    repos = repositories(token)
    if not any(r["private"] for r in repos):
        raise RuntimeError("No private personal repositories visible. Verify token scope.")
    counts = rank_counts(token, repos)
    defs = linguist()
    sizes = language_sizes(token, repos, defs)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    output = Path("public-profile-cards")
    output.mkdir(exist_ok=True)
    lang_card(output / "languages.svg", sizes, defs, stamp)
    stats_card(output / "stats.svg", counts, stamp)
    (output / "index.html").write_text(
        '<!doctype html><meta charset=utf-8><title>GitHub profile cards</title>'
        '<img src="stats.svg" alt="GitHub statistics"> '
        '<img src="languages.svg" alt="Most used languages">', encoding="utf-8")
    print("Generated two aggregate-only public SVGs. No repository names, files or secrets written.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Never print private resource paths, API payloads, or tracebacks.
        print(str(e) if type(e) is RuntimeError else "Profile card build failed (%s)." % type(e).__name__,
              file=sys.stderr)
        sys.exit(1)
