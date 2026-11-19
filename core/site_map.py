"""Bounded Firecrawl URL discovery; no report/LLM work and no raw HTML response."""
import hashlib
import time
from urllib.parse import urlsplit

from .credentials import secret_for_env
from . import postgres_cache
from .usage import record_api_usage


def discover_site(url, search=None):
    """Same-site links from Firecrawl map. `search` (optional, e.g. "IR") ranks links by relevance and
    returns at most 30, so pages a general map misses (an IR section on a subdomain) come first."""
    search = (search or "").strip()[:60] or None
    key = hashlib.sha256(("firecrawl-map:"+url+("|search:"+search if search else "")).encode()).hexdigest()
    dsn = postgres_cache.database_url()
    if dsn:
        try: cached = postgres_cache.read(dsn,"company_homepage","resource",key)
        except Exception: cached = None
        if cached and cached[2] and cached[2]>time.time(): return {**cached[0],"cache_hit":True}
    token = secret_for_env("FIRECRAWL_API_KEY")
    if not token: raise ValueError("Firecrawl map is not configured")
    from .firecrawl_budget import reserve_credits
    from .search_manager import _request
    import httpx
    reserve_credits(1, "map")
    with httpx.Client(headers={"Authorization": "Bearer " + token}, trust_env=False,
                      follow_redirects=False) as client:
        value = _request(client, "POST", "/map", deadline=time.monotonic()+25,
                         body={"url": url, "limit": 30 if search else 120, "sitemap": "include",
                               **({"search": search} if search else {})})
    data = value.get("data", value) if isinstance(value,dict) else value
    links = data.get("links", []) if isinstance(data,dict) else data
    if not isinstance(links,list): raise ValueError("Unexpected Firecrawl map response")
    root = (urlsplit(url).hostname or "").removeprefix("www.")
    result,seen = [],set()
    for item in links[:120]:
        if not isinstance(item,(str,dict)): continue
        link = item if isinstance(item,str) else item.get("url","")
        if not isinstance(link,str): continue
        parsed = urlsplit(link)
        host = (parsed.hostname or "").removeprefix("www.")
        if parsed.scheme not in {"http","https"} or parsed.username or parsed.password or not(host==root or host.endswith('.'+root)) or link in seen: continue
        seen.add(link);result.append({"url":link,"text":"" if isinstance(item,str) else str(item.get("title") or "")[:200]})
    payload={"page_links":result,"crawler":"firecrawl_map","cache_hit":False}
    record_api_usage("firecrawl","map",ok=True,result_count=len(result),metadata={"workflow":"site_map"})
    if dsn:
        try: postgres_cache.write(dsn,"company_homepage","resource",key,payload,time.time(),time.time()+86400)
        except Exception: pass
    return payload
