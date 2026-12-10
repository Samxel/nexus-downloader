import time

from auth import USER_AGENT, get_token, http_client
from config import (
    ALL_FILES_PER_CATEGORY, API_URL, APP_VERSION, DOWNLOAD_URL_ENDPOINT, FALLBACK_CATEGORIES, FILE_CATEGORIES,
    GRAPHQL_URL, NEXUS_SESSION_COOKIE, PROTOCOL_VERSION, RATE_LIMIT_WAIT_S,
)
from ui import log


class ApiError(Exception):
    pass


def api_get(path):
    while True:
        resp = http_client().get(f"{API_URL}{path}", headers={
            "Authorization": f"Bearer {get_token()}",
            "Application-Name": "Vortex",
            "Application-Version": APP_VERSION,
            "Protocol-Version": PROTOCOL_VERSION,
            "User-Agent": USER_AGENT,
        })
        if resp.status_code == 429:
            log("INFO", f"API rate limit hit, waiting {RATE_LIMIT_WAIT_S}s")
            time.sleep(RATE_LIMIT_WAIT_S)
            continue
        if not resp.ok:
            try:
                message = resp.json().get("message", "")
            except ValueError:
                message = resp.text[:200]
            raise ApiError(f"API {resp.status_code}: {message}")
        return resp.json()


game_ids = {}


def game_id(domain):
    if domain not in game_ids:
        game_ids[domain] = api_get(f"/games/{domain}.json")["id"]
    return game_ids[domain]


def mod_info(domain, mod_id):
    return api_get(f"/games/{domain}/mods/{mod_id}.json")


def mod_files(domain, mod_id, file_id=None):
    all_files = api_get(f"/games/{domain}/mods/{mod_id}/files.json")["files"]
    if file_id is not None:
        # Collections (and links with ?file_id=) pin one specific file.
        pinned = [f for f in all_files if f["file_id"] == file_id]
        if pinned:
            return pinned
        # archived files are left out of files.json but can still be fetched one by one
        try:
            return [api_get(f"/games/{domain}/mods/{mod_id}/files/{file_id}.json")]
        except ApiError:
            raise RuntimeError(f"pinned file {file_id} is no longer available on Nexus") from None
    files = [f for f in all_files if f["category_name"] in FILE_CATEGORIES]
    for category in FALLBACK_CATEGORIES:
        if files:
            break
        files = [f for f in all_files if f["category_name"] == category]
        if files:
            log("INFO", f"mod {mod_id}: no {'/'.join(sorted(FILE_CATEGORIES))} file, using {category}")
    if ALL_FILES_PER_CATEGORY:
        return files
    primary = [f for f in files if f["is_primary"]]
    return primary or sorted(files, key=lambda f: f["uploaded_timestamp"])[-1:]


COLLECTION_QUERY = """
query CollectionRevision($slug: String!, $revision: Int) {
  collectionRevision(slug: $slug, revision: $revision, viewAdultContent: true) {
    revisionNumber
    modCount
    collection { name slug game { domainName } }
    modFiles { fileId optional file { modId fileId name } }
  }
}
"""


def graphql(query, variables, auth=True):
    """POST a GraphQL query to the v2 API. Returns the `data` object."""
    headers = {
        "Application-Name": "Vortex",
        "Application-Version": APP_VERSION,
        "Protocol-Version": PROTOCOL_VERSION,
        "User-Agent": USER_AGENT,
    }
    if auth:
        headers["Authorization"] = f"Bearer {get_token()}"
    while True:
        resp = http_client().post(GRAPHQL_URL, json={"query": query, "variables": variables}, headers=headers)
        if resp.status_code == 429:
            log("INFO", f"GraphQL rate limit hit, waiting {RATE_LIMIT_WAIT_S}s")
            time.sleep(RATE_LIMIT_WAIT_S)
            continue
        break
    if resp.status_code in (401, 403) and auth:
        # public collections are readable without a token
        return graphql(query, variables, auth=False)
    if not resp.ok:
        raise ApiError(f"GraphQL {resp.status_code}: {resp.text[:200]}")
    body = resp.json()
    errors = body.get("errors")
    if errors:
        raise ApiError("GraphQL: " + "; ".join(e.get("message", "") for e in errors))
    return body.get("data") or {}


def collection(domain, slug, revision=None):
    """Resolve a collection link into its pinned mod files.

    Returns {name, slug, domain, revision, mods: [{mod_id, file_id, optional}]}.
    """
    revision_data = graphql(COLLECTION_QUERY, {"slug": slug, "revision": revision}).get("collectionRevision")
    if not revision_data:
        raise ApiError(f"no such collection or revision: {slug}" + (f"@{revision}" if revision else ""))
    info = revision_data.get("collection") or {}
    game_domain = (info.get("game") or {}).get("domainName") or domain
    mods = []
    for entry in revision_data.get("modFiles") or []:
        pinned = entry.get("file") or {}
        mod_id = pinned.get("modId")
        if not mod_id:
            continue
        mods.append({
            "mod_id": mod_id,
            "file_id": entry.get("fileId") or pinned.get("fileId"),
            "optional": bool(entry.get("optional")),
        })
    return {
        "name": info.get("name") or slug,
        "slug": info.get("slug") or slug,
        "domain": game_domain,
        "revision": revision_data.get("revisionNumber"),
        "mods": mods,
    }


def generate_download_url(domain, mod_id, file_id):
    resp = http_client().post(
        DOWNLOAD_URL_ENDPOINT,
        data={"game_id": str(game_id(domain)), "fid": str(file_id), "collection_id": "0"},
        cookies={"nexusmods_session": NEXUS_SESSION_COOKIE},
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://www.nexusmods.com",
            "Referer": f"https://www.nexusmods.com/{domain}/mods/{mod_id}?tab=files&file_id={file_id}",
        },
    )
    if not resp.ok:
        raise RuntimeError(f"download link request failed: HTTP {resp.status_code}")
    try:
        url = resp.json().get("url") if resp.text.startswith("{") else None
    except ValueError:
        url = None
    if not url:
        raise RuntimeError("no download link returned, session cookie probably expired")
    return url
