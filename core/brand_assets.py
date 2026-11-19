"""Capture the visible home-page brand, including CSS and inline SVG logos."""
import base64
import asyncio
import ipaddress
from urllib.parse import urlsplit

# Docker's resolver sometimes takes ~5 s on a first lookup; 2 s aborted real sites.
DNS_WAIT = 8


async def validate_public_url(value):
    url=urlsplit(value)
    if url.scheme not in {'http','https'} or not url.hostname or url.username or url.password or url.port not in {None,80,443}:raise ValueError('Unsupported brand URL')
    answers=await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(url.hostname,url.port or (443 if url.scheme=='https' else 80)),DNS_WAIT)
    if not answers or any(not ipaddress.ip_address(a[4][0]).is_global for a in answers):raise ValueError('Non-public brand URL')


def public_resource_router():
    hosts = {}
    async def route_public(route):
        try:
            url=urlsplit(route.request.url)
            if url.scheme not in {'http','https'} or url.username or url.password or url.port not in {None,80,443}: raise ValueError('Unsupported resource')
            if route.request.resource_type in {'media','font'}: raise ValueError('Unused resource')
            host=url.hostname
            if host not in hosts:
                answers=await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host,url.port or (443 if url.scheme=='https' else 80)),DNS_WAIT)
                hosts[host]=bool(answers) and all(ipaddress.ip_address(a[4][0]).is_global for a in answers)
            if not hosts[host]: raise ValueError('Non-public resource')
            await route.continue_()
        except Exception:
            await route.abort()
    return route_public


async def capture_brand(page):
    candidates = await page.evaluate('''() => {
      const found=[];
      for(const el of document.querySelectorAll('img,svg,[class*="logo" i],[id*="logo" i]')) {
        const r=el.getBoundingClientRect(),s=getComputedStyle(el);
        if(el.checkVisibility&&!el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}))continue;
        if(r.width<12||r.height<12||r.width>650||r.height>220||r.top>350||s.display==='none'||s.visibility==='hidden'||Number(s.opacity)===0)continue;
        const label=[el.id,el.getAttribute('class'),el.getAttribute('alt'),el.getAttribute('src')].join(' ');
        if(/partner|customer|facebook|youtube|instagram|고객|협력/i.test(label))continue;
        const brand=/logo|로고|\\bci\\b/i.test(label),header=!!el.closest('header,[role="banner"],#header,.header');
        const link=el.closest('a[href]');let home=false;
        try{const u=new URL(link?.href||'');home=u.origin===location.origin&&/^\\/(?:index[^/]*|main)?\\/?$/i.test(u.pathname)}catch{}
        if(!brand&&!(header&&home))continue;
        found.push({el,score:(brand?60:0)+(header?30:0)+(home?20:0),url:el.currentSrc||el.getAttribute('src')||null});
      }
      found.sort((a,b)=>b.score-a.score);
      return found.slice(0,3).map((c,i)=>{c.el.setAttribute('data-brand-capture',String(i));return {index:i,image_url:c.url,method:'browser_brand_capture'}});
    }''')
    for item in candidates:
        try:
            body=await page.locator(f'[data-brand-capture="{item["index"]}"]').screenshot(type='png',timeout=1500,animations='disabled')
            if body and len(body)<=2*1024*1024:
                return [{**item,'data_url':'data:image/png;base64,'+base64.b64encode(body).decode(),'source_url':page.url}]
        except Exception:
            continue
    # Browser tab icons (favicons) are never used as the company logo.
    return []
