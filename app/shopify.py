"""Shopify Admin API（読み取りと、タイトル・説明文だけの書き込み）。

認証は Dev Dashboard のアプリ forema-seo-bot の client credentials grant（24時間有効のトークンをその都度取る）。
鍵は ~/.secrets/shopify.env（SHOPIFY_SHOP / SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET）。

**書き込みはこのファイルの update_seo() だけ。** 変えられるのは
  - 記事: 記事タイトル・SEO タイトル・SEO 説明文
  - 商品・コレクション: SEO タイトル・SEO 説明文（write_products の権限が要る）
に限る。URL・本文・公開状態・商品名・価格・在庫・コレクション名・テーマを変える命令はここに無く、汎用の書き込み口も作らない。
"""
from __future__ import annotations

import re
import time

import requests
from dotenv import dotenv_values

from common import log

API_VERSION = "2026-10"
FIELDS = ("title", "seo_title", "seo_description")
FIELD_LABEL = {"title": "記事タイトル", "seo_title": "SEO タイトル", "seo_description": "SEO 説明文"}
META_KEY = {"seo_title": "title_tag", "seo_description": "description_tag"}
NEW_META_TYPE = {"seo_title": "single_line_text_field", "seo_description": "multi_line_text_field"}

ARTICLE_FIELDS = """
  id handle title updatedAt publishedAt isPublished blog { id handle title } body
  t: metafield(namespace: "global", key: "title_tag") { id type value }
  d: metafield(namespace: "global", key: "description_tag") { id type value }
"""


class ShopifyError(RuntimeError):
    pass


class Shopify:
    def __init__(self, cfg: dict):
        env = dotenv_values(cfg["shopify"]["env_file"])
        self.shop = env.get("SHOPIFY_SHOP")
        self._cid, self._secret = env.get("SHOPIFY_CLIENT_ID"), env.get("SHOPIFY_CLIENT_SECRET")
        if not (self.shop and self._cid and self._secret):
            raise ShopifyError(f"{cfg['shopify']['env_file']} に SHOPIFY_SHOP / CLIENT_ID / CLIENT_SECRET がありません")
        self._token: str | None = None
        self._token_at = 0.0

    # ---- 通信
    def _get_token(self) -> str:
        if self._token and time.time() - self._token_at < 20 * 3600:
            return self._token
        r = requests.post(f"https://{self.shop}.myshopify.com/admin/oauth/access_token",
                          data={"grant_type": "client_credentials", "client_id": self._cid,
                                "client_secret": self._secret}, timeout=30)
        if r.status_code != 200:
            raise ShopifyError(f"トークン取得に失敗: HTTP {r.status_code} {r.text[:200]}")
        self._token, self._token_at = r.json()["access_token"], time.time()
        return self._token

    def _gql(self, query: str, variables: dict | None = None) -> dict:
        url = f"https://{self.shop}.myshopify.com/admin/api/{API_VERSION}/graphql.json"
        for attempt in range(4):
            r = requests.post(url, json={"query": query, "variables": variables or {}}, timeout=60,
                              headers={"X-Shopify-Access-Token": self._get_token()})
            if r.status_code in (429, 502, 503, 504):
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise ShopifyError(f"HTTP {r.status_code} {r.text[:300]}")
            d = r.json()
            errs = d.get("errors")
            if errs and any((e.get("extensions") or {}).get("code") == "THROTTLED" for e in errs):
                time.sleep(2 * (attempt + 1))
                continue
            if errs:
                raise ShopifyError(f"GraphQL エラー: {str(errs)[:300]}")
            return d["data"]
        raise ShopifyError("Shopify が混雑していて応答しません（再試行の上限）")

    # ---- 読み取り
    @staticmethod
    def _article(node: dict) -> dict:
        return {
            "id": node["id"], "blog": node["blog"]["handle"], "blog_title": node["blog"]["title"],
            "handle": node["handle"], "url": f"/blogs/{node['blog']['handle']}/{node['handle']}",
            "updated_at": node["updatedAt"], "published_at": node.get("publishedAt"),
            "is_published": node.get("isPublished"), "body": node.get("body") or "",
            "title": node["title"],
            "seo_title": (node.get("t") or {}).get("value") or "",
            "seo_description": (node.get("d") or {}).get("value") or "",
            "_meta_type": {"seo_title": (node.get("t") or {}).get("type"),
                           "seo_description": (node.get("d") or {}).get("type")},
        }

    def article_by_path(self, path: str) -> dict | None:
        """/blogs/<blog>/<handle> の記事。無ければ None。"""
        m = re.fullmatch(r"/blogs/([^/]+)/([^/]+)/?", path or "")
        if not m:
            return None
        blog, handle = m.groups()
        d = self._gql("query($q: String!) { articles(first: 10, query: $q) { nodes { %s } } }" % ARTICLE_FIELDS,
                      {"q": f"handle:'{handle}'"})
        for n in d["articles"]["nodes"]:
            if n["handle"] == handle and n["blog"]["handle"] == blog:
                return self._article(n)
        return None

    def article_by_id(self, gid: str) -> dict | None:
        d = self._gql("query($id: ID!) { article(id: $id) { %s } }" % ARTICLE_FIELDS, {"id": gid})
        return self._article(d["article"]) if d.get("article") else None

    # 商品・コレクションも、記事と同じ形（id・url・title・seo_title・seo_description・body）で返す
    _SHOP_FIELDS = "id handle title updatedAt descriptionHtml seo { title description }"

    @staticmethod
    def _shop_item(node: dict) -> dict:
        kind = "products" if node["id"].startswith("gid://shopify/Product/") else "collections"
        return {"id": node["id"], "handle": node["handle"], "url": f"/{kind}/{node['handle']}",
                "updated_at": node["updatedAt"], "body": node.get("descriptionHtml") or "", "title": node["title"],
                "seo_title": node["seo"]["title"] or "", "seo_description": node["seo"]["description"] or ""}

    def item_by_path(self, path: str) -> dict | None:
        m = re.fullmatch(r"/(products|collections)/([^/]+)/?", path or "")
        if not m:
            return self.article_by_path(path)
        field = "productByIdentifier" if m[1] == "products" else "collectionByIdentifier"
        d = self._gql("query($h: String!) { x: %s(identifier: {handle: $h}) { %s } }" % (field, self._SHOP_FIELDS), {"h": m[2]})
        return self._shop_item(d["x"]) if d.get("x") else None

    def item_by_id(self, gid: str) -> dict | None:
        kind = gid.split("/")[3] if gid.startswith("gid://shopify/") else ""
        if kind == "Article":
            return self.article_by_id(gid)
        if kind not in ("Product", "Collection"):
            raise ShopifyError(f"対象外の ID: {gid}")
        d = self._gql("query($id: ID!) { x: %s(id: $id) { %s } }" % (kind.lower(), self._SHOP_FIELDS), {"id": gid})
        return self._shop_item(d["x"]) if d.get("x") else None

    def scopes(self) -> set[str]:
        d = self._gql("{ currentAppInstallation { accessScopes { handle } } }")
        return {s["handle"] for s in d["currentAppInstallation"]["accessScopes"]}

    def recently_updated_articles(self, since_iso: str) -> list[dict]:
        d = self._gql("""query($q: String!) { articles(first: 100, query: $q, sortKey: UPDATED_AT, reverse: true) {
                           nodes { handle title updatedAt blog { handle } } } }""",
                      {"q": f"updated_at:>='{since_iso}'"})
        return [{"url": f"/blogs/{n['blog']['handle']}/{n['handle']}", "title": n["title"],
                 "updated_at": n["updatedAt"]} for n in d["articles"]["nodes"]]

    def page_info(self, path: str) -> dict | None:
        """調査用: 記事・商品・コレクションの現在のタイトル等（読むだけ）。"""
        if path.startswith("/blogs/"):
            a = self.article_by_path(path)
            if a:
                return {"種類": "記事", "タイトル": a["title"], "SEO タイトル": a["seo_title"] or "（未設定）",
                        "SEO 説明文": a["seo_description"] or "（未設定）", "最終更新": a["updated_at"],
                        "公開日": a["published_at"], "見出し": headings(a["body"])}
            return None
        m = re.fullmatch(r"/(products|collections)/([^/]+)/?", path or "")
        if not m:
            return None
        kind, handle = m.groups()
        field = "productByIdentifier" if kind == "products" else "collectionByIdentifier"
        d = self._gql("query($h: String!) { x: %s(identifier: {handle: $h}) { title updatedAt seo { title description } } }"
                      % field, {"h": handle})
        x = d.get("x")
        if not x:
            return None
        return {"種類": "商品" if kind == "products" else "コレクション", "タイトル": x["title"],
                "SEO タイトル": x["seo"]["title"] or "（未設定）", "SEO 説明文": x["seo"]["description"] or "（未設定）",
                "最終更新": x["updatedAt"]}

    def _pages(self, query: str, root: str) -> list[dict]:
        out, after = [], None
        while True:
            c = self._gql(query, {"a": after})[root]
            out += c["nodes"]
            if not c["pageInfo"]["hasNextPage"]:
                return out
            after = c["pageInfo"]["endCursor"]

    def products_with_reviews(self) -> list[dict]:
        """販売中の全商品とレビュー（poingpong.reviews の JSON）。投稿者名を含むので、呼び出し側で必ず落とす。"""
        return self._pages("""query($a: String) { products(first: 25, after: $a, query: "status:active", sortKey: ID) {
            pageInfo { hasNextPage endCursor } nodes { legacyResourceId handle title onlineStoreUrl seo { title }
              reviews: metafield(namespace: "poingpong", key: "reviews") { value } } } }""", "products")

    def collections(self) -> list[dict]:
        return self._pages("""query($a: String) { collections(first: 100, after: $a) {
            pageInfo { hasNextPage endCursor } nodes { handle title seo { title } } } }""", "collections")

    def article_titles(self) -> list[dict]:
        nodes = self._pages("""query($a: String) { articles(first: 100, after: $a) {
            pageInfo { hasNextPage endCursor } nodes { handle title isPublished blog { handle } } } }""", "articles")
        return [{"url": f"/blogs/{n['blog']['handle']}/{n['handle']}", "title": n["title"]}
                for n in nodes if n["isPublished"]]

    def shopifyql(self, q: str) -> list[dict] | None:
        """ShopifyQL（読み取り）。権限（read_reports と保護された顧客データ レベル2）が無ければ None。"""
        try:
            d = self._gql("query($q: String!) { shopifyqlQuery(query: $q) { parseErrors tableData { rows } } }", {"q": q})
        except ShopifyError as e:
            if "Access denied" in str(e) or "ACCESS_DENIED" in str(e):
                return None
            raise
        d = d["shopifyqlQuery"]
        if d["parseErrors"]:
            raise ShopifyError(f"ShopifyQL エラー: {str(d['parseErrors'])[:300]}")
        return d["tableData"]["rows"] if d["tableData"] else []

    # ---- 書き込み（唯一の書き込み口）
    def update_seo(self, gid: str, values: dict, current: dict) -> None:
        """values の項目だけを変える。current は直前に読んだ同じページ（item_by_id の戻り値）。"""
        if current["id"] != gid:
            raise ShopifyError(f"読み込んだページと書き込み先が違います: {gid}")
        if gid.startswith("gid://shopify/Article/"):
            self._update_article_seo(gid, values, current)
        elif gid.startswith("gid://shopify/Product/"):
            self._update_shop_seo("productUpdate", "product", "ProductUpdateInput", gid, values, current)
        elif gid.startswith("gid://shopify/Collection/"):
            self._update_shop_seo("collectionUpdate", "collection", "CollectionUpdateInput", gid, values, current)
        else:
            raise ShopifyError(f"書き換えられない種類です: {gid}")

    def _update_shop_seo(self, mutation: str, arg: str, input_type: str, gid: str, values: dict, current: dict) -> None:
        unknown = set(values) - {"seo_title", "seo_description"}
        if unknown:
            raise ShopifyError(f"商品・コレクションで書き込みが許可されていない項目: {sorted(unknown)}")
        # 片方だけ送るともう片方がどうなるかに頼らず、両方を明示する（空文字は未設定に戻す）
        seo = {"title": values.get("seo_title", current["seo_title"]),
               "description": values.get("seo_description", current["seo_description"])}
        d = self._gql("mutation($x: %s!) { r: %s(%s: $x) { %s { id } userErrors { field message } } }"
                      % (input_type, mutation, arg, arg), {"x": {"id": gid, "seo": seo}})
        if d["r"]["userErrors"]:
            raise ShopifyError(f"{mutation} が拒否されました: {d['r']['userErrors']}")
        log(f"Shopify 更新: {gid} {sorted(values)}")

    def _update_article_seo(self, gid: str, values: dict, current: dict) -> None:
        """記事の3項目を values の値にする。空文字の SEO 項目は削除（未設定に戻す）。
        current は直前に読んだ記事（metafield の型を合わせるため）。"""
        unknown = set(values) - set(FIELDS)
        if unknown:
            raise ShopifyError(f"書き込みが許可されていない項目: {sorted(unknown)}")
        if not gid.startswith("gid://shopify/Article/"):
            raise ShopifyError(f"記事以外は書き換えられません: {gid}")
        article_input: dict = {}
        metafields, deletes = [], []
        for f, v in values.items():
            if f == "title":
                if not v.strip():
                    raise ShopifyError("記事タイトルを空にはできません")
                article_input["title"] = v
            elif v.strip():
                metafields.append({"namespace": "global", "key": META_KEY[f], "value": v,
                                   "type": current["_meta_type"].get(f) or NEW_META_TYPE[f]})
            else:
                deletes.append({"ownerId": gid, "namespace": "global", "key": META_KEY[f]})
        if metafields:
            article_input["metafields"] = metafields
        if article_input:
            d = self._gql("""mutation($id: ID!, $a: ArticleUpdateInput!) { articleUpdate(id: $id, article: $a) {
                               article { id } userErrors { field message } } }""", {"id": gid, "a": article_input})
            errs = d["articleUpdate"]["userErrors"]
            if errs:
                raise ShopifyError(f"articleUpdate が拒否されました: {errs}")
        if deletes:
            d = self._gql("""mutation($m: [MetafieldIdentifierInput!]!) { metafieldsDelete(metafields: $m) {
                               deletedMetafields { key } userErrors { field message } } }""", {"m": deletes})
            errs = d["metafieldsDelete"]["userErrors"]
            if errs:
                raise ShopifyError(f"metafieldsDelete が拒否されました: {errs}")
        log(f"Shopify 更新: {gid} {sorted(values)}")


def headings(html: str, limit: int = 30) -> list[str]:
    """本文の h2/h3 見出し（タグを外した文字）。"""
    out = []
    for lv, inner in re.findall(r"<h([23])[^>]*>(.*?)</h\1>", html or "", re.S | re.I):
        text = re.sub(r"<[^>]+>", "", inner).strip()
        if text:
            out.append(("　" if lv == "3" else "") + text)
    return out[:limit]


def body_text(html: str, limit: int = 1500) -> str:
    """本文の先頭（タグを外した文字）。"""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:limit]
