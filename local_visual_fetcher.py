import os, time, httpx
from dotenv import load_dotenv

load_dotenv()

def _headers():
    ua = (os.getenv("WIKIMEDIA_USER_AGENT") or "").strip() or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) yt-insta-bot/1.0 (contact@example.com)"
    return {"User-Agent": ua, "Accept": "image/*,*/*;q=0.8", "Referer": "https://commons.wikimedia.org/"}

def search_unsplash(query, limit=5):
    key = (os.getenv("UNSPLASH_ACCESS_KEY") or "").strip()
    if not key:
        print("Unsplash skipped: UNSPLASH_ACCESS_KEY empty")
        return []
    r = httpx.get("https://api.unsplash.com/search/photos", params={"query": query, "per_page": limit}, headers={"Authorization": f"Client-ID {key}", "Accept-Version": "v1"}, timeout=25.0, follow_redirects=True)
    if r.status_code >= 400:
        print(f"Unsplash error {r.status_code}: {r.text[:200]}")
        return []
    out = []
    for p in (r.json().get("results") or []):
        u = (p.get("urls") or {}).get("regular") or (p.get("urls") or {}).get("small")
        if u:
            out.append({"source": "unsplash", "url": u, "mime": "image/jpeg"})
    return out

def search_wikimedia(query, limit=5):
    try:
        r = httpx.get("https://commons.wikimedia.org/w/api.php", params={"action": "query", "format": "json", "generator": "search", "gsrsearch": query, "gsrnamespace": 6, "gsrlimit": limit * 3, "prop": "imageinfo", "iiprop": "url|mime"}, headers=_headers(), timeout=25.0, follow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        print(f"Wikimedia skipped ({query}): {e}")
        return []
    pages = (r.json().get("query") or {}).get("pages") or {}
    out = []
    for _, page in pages.items():
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        mime = (infos[0].get("mime") or "").lower()
        u = infos[0].get("url")
        if u and (mime.startswith("image/") or mime.startswith("video/")):
            out.append({"source": "wikimedia", "url": u, "mime": mime})
        if len(out) >= limit:
            break
    return out

def download_visuals(query, out_dir="work/local_visuals", max_files=5):
    os.makedirs(out_dir, exist_ok=True)
    items = search_unsplash(query, max_files)
    print("Unsplash count:", len(items))
    if len(items) < max_files:
        w = search_wikimedia(query, max_files)
        print(f"Wikimedia '{query}' count:", len(w))
        items.extend(w)
    seen, unique, saved = set(), [], []
    for it in items:
        if it["url"] not in seen:
            seen.add(it["url"])
            unique.append(it)
    with httpx.Client(timeout=35.0, headers=_headers(), follow_redirects=True) as client:
        for i, it in enumerate(unique, 1):
            if len(saved) >= max_files:
                break
            m = it["mime"]
            ext = ".gif" if "gif" in m else (".png" if "png" in m else (".mp4" if "mp4" in m else (".webm" if "webm" in m else ".jpg")))
            dest = os.path.join(out_dir, f"media_{i:02d}{ext}")
            try:
                if it["source"] == "wikimedia":
                    time.sleep(1.5)
                resp = client.get(it["url"])
                resp.raise_for_status()
                if len(resp.content) >= 512:
                    with open(dest, "wb") as f:
                        f.write(resp.content)
                    saved.append(dest)
            except Exception as e:
                print("Skip:", it["url"], e)
    return saved

if __name__ == "__main__":
    print("Downloaded:", download_visuals(os.getenv("VISUAL_QUERY", "moon")))
