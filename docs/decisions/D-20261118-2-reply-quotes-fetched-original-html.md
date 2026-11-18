---
id: D-20261118-2
date: 2026-11-18
status: accepted
title: 回信引用改用即時取回的原信 HTML，信庫仍不存 HTML
---

## Context

[D-20261105-1](D-20261105-1-table-fidelity-without-storing-html.md) 否決了「保留原信 HTML 並用於引用」，理由是剩下的只是外觀問題、只影響經 bes 寄出的引用，不值得加 schema、清理外部內容、整批回補的成本。

2026-11-18 Sean 看了三封實際經 bes 寄出的回信：引用區塊裡客戶的簽名圖變成 `[https://...]` 字樣、表格變成 `a | b | c |`、中文信一兩個字就換行。他指出的風險不只是醜：客戶日後往下翻往來紀錄，會看到自己寄出的信長得不像當初寄的樣子，可能懷疑「以前的信是不是被刪改了」。這是業務信任的風險，是 D-20261105-1 權衡時沒有的理由。

根因（`#136` 診斷）：引用區塊只拿信庫的 `body_text`。信同時帶純文字版時，入庫存的是寄件端的純文字版（D-20261105-1 實測段落），HTML 從頭到尾沒有進到回信。

## Decision

回信的 HTML 引用**原信本身的 HTML**，原信在擬稿當下取回，不存進信庫：

1. 用寄件設定裡的 IMAP 帳號（與寄出後 APPEND 到寄件備份同一個帳號與連線方式），以匯出原信同一套查找與 Message-ID 驗證取回原信 RFC822。唯讀 SELECT、`BODY.PEEK[]`，不改信件旗標。
2. 取原信 HTML 本文（解碼沿用入庫的字元集救援），只去掉讀者看不到的主動內容：script、frame、embed／object、`<meta>`（含 refresh 轉址）、`<base>`、`<link>`（郵件用戶端本來就不載入外部樣式表）、`on*` 事件屬性、任何屬性值裡的 `javascript:`／`vbscript:` 網址、連結開 `data:` 文件。**刪掉或改寫會改變讀者看到的內容時不刪不改，改成整段退回**（Sean 2026-11-18 裁決，#136）：`<form>`（改寫成 `<div>` 會讓 `form.note{…}`、`div > p`、`:nth-of-type` 與 quirks-mode form margin 失真）、表單控制項（`<input>`／`<button>`／`<select>`／`<textarea>`），以及 style 屬性或 `<style>` 內文含 `expression(`／script URL／`@import`（CSS 先照渲染器的讀法去掉註解、解開跳脫字元再判斷，`@\69mport` 一樣算 `@import`）——刪掉或改寫會讓原信少了可見元件或改變排版，引用卻仍標成原信，與「原信缺圖 → 退回」同一原則。樣式、遠端圖片、連結、Outlook 條件註解照原樣保留。引用片段由清理後的整棵樹**就地轉換**而來，不從文件挑片段（#136 路線變更二／三）：`<head>` 只拆掉外殼，`<head>` 的 `<style>` 與條件註解留在原位；只丟 DOCTYPE 與文件 `<title>`；若原信含有 `<body>`，則超過一個 `<body>`、`</body>` 之後（含 `</html>` 之後）出現任何元素或非 ASCII 空白文字、或 `</head>` 與 `<body>` 之間（含 `<html>` 之前）出現非 HTML5 可歸位至 `<head>` 之元素（`<style>`／`<meta>`／`<link>`／`<title>`／`<base>`／`<script>`／`<noscript>`／`<template>` 以外）或非 ASCII 空白文字時，一律退回（註解與條件註解允許）；`<html>` 與 `<body>` **各自就地改名成 `<div>`**，保留兩層巢狀與各自清理後的屬性（`class`、`lang`、`xmlns:v`、`style`……，不再拆掉 `<html>` 或把屬性併進 `<body>`）。`<body>` 轉成 `<div>` 時，只有 body 專屬的呈現屬性改寫：六項呈現提示（`bgcolor`／`text`／`background`／`link`／`vlink`／`alink`）走同一套允許清單分析。`bgcolor`／`text`／`link`／`vlink`／`alink` 僅翻譯 `#` 加 3 或 6 碼十六進位或 CSS Color 4 具名顏色（瀏覽器舊式解析與 CSS 一致的集合；所有 CSS／HTML 空白與大小寫比對皆僅依規格使用 ASCII 空白與 ASCII 大小寫摺疊，排除 NBSP 等 Unicode 空白），其餘非空白值一律退回（避免舊式色碼解析與 CSS 落差改變外觀）。此外，若原信任何 `class` 屬性或 `<style>`（CSS 正規化後）已出現保留類別名稱 `mailattic-quoted-body`（ASCII 不分大小寫），一律退回。當至少建立一個外殼 `<div>`（原信含 `<html>` 或 `<body>`）時，會掃描渲染視圖內所有 `<style>`（含條件註解與 `@media`／`@supports` 等巢狀區塊內，跳過 `@font-face`／`@page`／`@list` 與 at-rule 前導字；於保留字串內註解之 CSS 正規化文字上執行）：若任何選擇器含 `-of-type` 偽類、功能性偽類（`:is(`／`:where(`／`:not(`／`:has(`／`:matches(`／`:-webkit-any(`／`:-moz-any(`）、`:root`、任何位置出現 `div` 型別權杖且該複合選擇器缺乏兩層外殼皆未帶有的排除用 `.class` 或 `#id`、或前導字括號／引號不平衡無法掃描，即整段退回。只要 `<body>` 帶有上述六項呈現提示任一項，就會要求渲染視圖沒有 `<style>`、或所有 `<style>`（含條件註解內）皆落在**封閉 CSS 文法允許清單**內（`<style>` 只能無屬性或只有 `type="text/css"`；跳脫字元只能出現在字串內，`<!--`／`-->` 只在頭尾；頂層只允許 `@font-face`／`@page`／Word 的 `@list` 與簡單的 tag／class／`a:link`／`a:visited` 選擇器，組合子只有空白與 `>`；宣告不含 `all` 與 `!important`）。另收兩個 Outlook 固定輸出、可證明碰不到連結的形狀：`..MsoChpDefault` 這類雙點選擇器在 CSS 是無效選擇器，瀏覽器整條規則丟棄，視為不存在；條件註解裡 VML 用的 `v\:*`／`o\:*`／`w\:*`，主體型別不是 `a`，不覆蓋也不競爭（這是字串外唯一允許的跳脫）。在允許清單內：`bgcolor`／`text`／`background` 僅在沒有任何規則的主體複合選擇器能匹配 `<body>`（型別為 `body` 或僅含 `<body>` 皆帶有的 `.class`）時才轉成行內 CSS，否則退回；`link`／`vlink`／`alink` 若已被 live 頂層設有效 `color`（`#` 加 3／4／6／8 碼十六進位或 CSS Color 4 具名顏色；`windowtext`、`rgb(...)` 等不計入覆蓋）的 `a`／`a:<pseudo>`（`alink` 僅認 `a`）覆蓋則丟棄，若存在可能匹配 `<a>` 的規則（`a`、`a:link`/`a:visited` 對應狀態、或無型別 `.class` 且渲染視圖內有帶齊該組 class 的 `<a>`）則整段退回，其餘才轉成只作用在引用區塊的連結顏色規則；允許清單外一律退回。以元素名稱指向 `body` 或 `html` 的樣式規則（`body{…}`、`html{…}`）對不到轉成 `<div>` 的外殼，接受此限制。原信 `<head>` 的樣式表搬進引用後是整封信共用，寫得寬的規則（如 `p{…}`）也會套到我們的回信文字上；這與 Outlook 自己回信時作用範圍的限制相同，接受此限制。以上等價論證都以 HTML／CSS 規格（瀏覽器語意）為基準；客戶若用 Outlook 桌面版（Word 引擎），實際渲染可能另有差異，這一點在本次改動前後相同。
   - **渲染視圖與遞迴清理**：清理器、屬性／`<style>` `cid:` 收集器、以及後置檢查共用同一份「渲染視圖」定義：live markup，加上每個 downlevel-hidden 條件註解（`<!--[if …]>…<![endif]-->`）內文遞迴當成子文件處理後包回原定界符，加上 downlevel-revealed `<![if …]>…<![endif]>` 區段與混合式條件註解（`<!--[if …]><!-->…<!--<![endif]-->` 及 `<!-- -->` 變體，視為配對的 revealed-section 標記，標記本身原樣保留）。普通註解（非 `[if` 開頭）不屬於渲染視圖，不清理也不收 `cid:`。條件註解內文若無主動內容則原樣保留不重新序列化，避免改寫 Word 的 VML 細節。`cid:` 引用必須為標準字面（依 WHATWG URL 前處理去掉 tab／LF／CR 與頭尾 C0／空白前後所收到的 `cid:` **有序比對清單**必須完全一致，且 id 不得含 `"'()<>\` 等字元〔屬性值取至下一個空白或結尾、CSS 取 `url(...)` 權杖內〕，否則退回），比對附件與 `Content-ID` 之前依 RFC 2392 做百分號解碼（`urllib.parse.unquote`）。
   - **Fail-closed 後置檢查**：寫入草稿的最終 HTML 字串會重新 parse、建立渲染視圖並斷言：(a) 無任何主動內容，(b) 渲染視圖中每個必填 `cid:` 都對到草稿實際附上的 image part（`<a href>`／`<area href>` 裡的 `cid:` 屬連結而非圖片，不強制解析，原信有附該 part 時照樣附上、沒有時保留原連結；其餘 `src`／`background`／VML／`style`／`<style>` 的 `cid:` 仍須全部解析）；任何違規或無法分類的結構（未閉合或巢狀條件註解、未知 `<!` 宣告）整段退回信庫純文字並給出原因。
3. 被引用的 `cid:` 內嵌圖以 `multipart/related` 跟 HTML 放在一起，不進附件清單；僅允許附加 `image/*` 且非 `image/svg+xml` 的部分，若 `<a href>`／`<area href>` 裡的 `cid:` 指向不可附加的部分（如 PDF 或 SVG）則整段退回，必填 `cid:` 指向不可附加部分則視為缺圖退回。
4. 寄件設定的字體只套在回信本文與引用標頭，不套在原信上。
5. 取不到或退回時（PST 來源、寄件設定沒有 IMAP 帳號、伺服器上已刪、連線失敗、原信沒有 HTML、原信引用的 `cid:` 圖片在原信裡找不到或同一個 Content-ID 對到兩張不同的圖或 `cid:` 寫法非標準字面或連結指向不可附加的附件、含 `<form>`／表單控制項／主動樣式、原信在 `<body>` 外含有可見內容或多個 `<body>`、原信已使用保留類別 `mailattic-quoted-body`、樣式表選擇器會因外殼 `<div>` 改名而改判或含 `-of-type`／功能性偽類／`:root`、`<body>` 顏色為舊式 HTML 色碼、`<body bgcolor/text/background/link/vlink/alink>` 樣式表落在封閉文法允許清單外或與之競爭、後置檢查拒絕）退回信庫純文字，並**一定說明原因與意義**：CLI 印 `Quote: stored text (<原因>)` 與 `Quote notice: <說明>`，MCP 回 `quote_source`／`quote_note`／`quote_notice`。
6. 純文字替代版照舊引用信庫文字。

驗收以客戶原信 `.eml` 為準：引用區塊的可見文字、圖片順序、表格格子、段落數與原信 HTML 本文一致，每個 `cid:` 都在草稿裡找得到。

## Rejected alternatives

- **入庫時另存 HTML**（D-20261105-1 否決的原提案）：要加 schema 並整批回補，而回信幾乎都是回近期的信，原信還在伺服器上；即時取回就夠。
- **只改善純文字的 HTML 排版**（段落、表格轉回 `<table>`）：寄件端純文字版已經丟掉圖片與欄位對應，做不出「跟客戶寄出的一樣」。
- **取不到原信就拒絕擬稿**：PST 時代的舊信與已從伺服器刪除的信會完全無法回覆；改成退回並明講原因，由呈審時的人決定。

## Consequences

- 擬回覆多一次 IMAP 往返（30 秒逾時）；伺服器不通時草稿照樣產生，只是退回純文字並標明。
- PST 來源的錨點仍引用純文字；若之後常回覆 PST 時代的信，再考慮經 Outlook 取 `HTMLBody`。
- 引用的原信 HTML 是外部內容，進入寄出的信。清理範圍刻意只到主動內容，維持「跟客戶寄出的一樣」；若日後出現需要擋的形狀，加在 `reply_quote.py` 的清理清單。
- D-20261105-1 其餘決定（信庫不存 HTML、表格保真三層）不變。
