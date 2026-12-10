---
id: D-20261118-2
date: 2026-11-18
status: accepted
title: 回信引用改用即時取回的原信 HTML（允許清單清洗），信庫仍不存 HTML
---

## Context

[D-20261105-1](D-20261105-1-table-fidelity-without-storing-html.md) 否決了「保留原信 HTML 並用於引用」，理由是剩下的只是外觀問題、只影響經 bes 寄出的引用。2026-11-18 Sean 檢視實際經 bes 寄出的回信，指出引用區塊裡的簽名圖變成 `[https://...]`、表格變成 `a | b | c |`、中文信斷行失真，會讓客戶懷疑「以前的信是不是被刪改了」，屬業務信任風險。

此前歷經路線 1–4（在 `BeautifulSoup` `html.parser` 上嘗試以黑名單／封閉 CSS 規則／條件註解子文件就地刪改），每輪審查皆因解析器與瀏覽器的語意落差（`svg` 內 `<style>`、`position:var(--x)`、未錨定的 `cid:` 比對、`<xmp>`、表單控制項文字等）而出現繞過。因此在第三次停損後改採 **路線五**：放棄「在原信樹上找壞東西刪掉」，改為只輸出允許清單內的標籤、屬性、網址與安全行內 CSS（Sean 裁決：改採路線五，且背景圖屬裝飾可不帶）。

## Decision

回信的 HTML 引用**原信本身的 HTML**，原信在擬稿當下取回，不存進信庫：

1. **取回原信**：用寄件設定裡的 IMAP 帳號（唯讀 SELECT、`BODY.PEEK[]`）取回原信 RFC822，沿用入庫的字元集救援解碼（`_detect_and_decode`、`_without_lone_surrogates`）。
2. **允許清單清洗（`nh3==0.3.7` + `tinycss2==1.4.0`）**：
   - 依賴釘選：`nh3==0.3.7`（內建 Rust `ammonia` 4.1.4 + `html5ever`，不採用剛於 2026-11-17 釋出、過新的 `0.3.8`）、`tinycss2==1.4.0`、`html5lib==1.1`。
   - **允許標籤（`ALLOWED_TAGS`）**：僅一般排版與文字標籤（`a`, `p`, `div`, `span`, `table`/`tbody`/`thead`/`tfoot`/`tr`/`td`/`th`/`col`/`colgroup`/`caption`, `ul`/`ol`/`li`/`dl`/`dt`/`dd`, `h1`–`h6`, `b`/`strong`/`i`/`em`/`u`/`s`/`strike`/`del`/`ins`/`mark`/`small`/`big`/`sub`/`sup`, `font`, `blockquote`/`pre`/`code`/`kbd`/`samp`/`tt`/`q`/`cite`/`abbr`/`address`/`center`, `br`/`hr`, `img`）。排除 `svg`、`math`、`script`、`style`、`title`、`template`、`iframe`、`object`、`form`、`input`、`button`、`select`、`option`、`textarea`、`xmp`、`noscript`、`base`、`link`、`meta`。
   - **連內容一併移除（`CLEAN_CONTENT_TAGS`）**：`script`、`style`、`title`、`template`。其餘未列入允許清單的標籤由 `nh3` 拆殼（unwrap）保留可見文字（例如 `<button>`、`<textarea>`、`<select>`/`<option>`、`<form>`、`<object>`、`<xmp>`、`<noscript>`）；`<input value="...">` 無子節點故不保留（可接受，罕見）。
   - **HTML 註解與 VML**：`strip_comments=True`，所有註解（含 Outlook 條件註解與 VML）一律丟棄，屬已接受的外觀差異。
   - **允許屬性（`ALLOWED_ATTRIBUTES`）**：每標籤最小集，含通用 `style`, `dir`, `lang`, `title`, `align`, `valign`；`a` 含 `href`（`nh3` 自動加 `rel="noopener noreferrer"`）；`img` 含 `src`, `alt`, `width`, `height`, `border`；表格與儲存格含 `colspan`, `rowspan`, `width`, `height`, `bgcolor`, `border`, `cellpadding`, `cellspacing`；`font` 含 `color`, `face`, `size`；`hr` 含 `width`。排除 `class`、`id`、`background`、`srcset` 與所有 `on*` 事件屬性。背景圖（`background` 屬性與 CSS `background`/`background-image`）依 Sean 裁決屬裝飾，不帶入。
   - **行內 `style` 過濾（`tinycss2`）**：只保留安全屬性白名單（顏色、`background-color`、字型、對齊、裝飾、行高、邊框、`padding*`、`width`/`height`/`max-width`/`min-width`/`max-height`/`min-height`、`list-style-type`、`direction`、`unicode-bidi`），排除 `position`、`top`/`right`/`bottom`/`left`/`inset*`、`margin*`、`z-index`、`transform*`、`float`、`clip*`、`display`、`visibility`、`opacity`、`content`、`behavior`、`-moz-binding`、`background`/`background-image`、`mso-*` 與自訂屬性 `--*`；值 token 僅允許 `rgb`/`rgba`/`hsl`/`hsla` 函式，禁止 `url(`、`var(` 與負數，並以 `tinycss2` 重新序列化。
   - **網址過濾**：套用 WHATWG 前處理（去頭尾 C0+空白、移除 tab/LF/CR）。`a@href` 僅留 `http`/`https`/`mailto`；`img@src` 僅留 `http`/`https`、`data:image/(png|gif|jpeg|webp)` 與可解析的 `cid:`；`url_relative="deny"`。`data:` 點陣圖不在 #136 路線五留言列的 http／https／cid 之內，是實作時的技術決定：這四種格式不會執行任何東西，拿掉會讓原信的內嵌圖消失（路線四定義的缺陷「原信圖片被弄丟」）；SVG 與其他 `data:` 類型一律不放。
3. **`cid:` 收集與附件**：
   - 清洗前先索引原信所有非歧義的 `image/*`（非 `image/svg+xml`）part；`application/octet-stream` 但內容帶 PNG／JPEG／GIF／WebP 檔頭簽名的 part 也一併索引，以該圖片類型附上（真實信件有寄件端把 `<img>` 引用的 PNG 標成通用二進位，抽查 412 封中有 12 個；不認就丟掉原信顯示的插圖，違反「一般 `<img>` 插圖一律照附」）。Content-ID 或檔名含控制字元時：該 part 不建索引（Content-ID），或丟掉檔名只附圖（檔名）。
   - `cid:` 依 RFC 2392 百分號解碼後對照索引；找到則改寫為正規化的 `cid:<encoded>`；找不到則移除 `src` 保留 `alt`、不退回純文字。
   - 實際附上的 `inline_parts` **只從清洗後的輸出**（以 `html5lib` 解析 `<img src="cid:...">`）收集，絕不掃描原信原文。
4. **獨立雙解析器後置檢查（`verify_quoted_html`）**：
   - 以 `html5lib==1.1`（獨立於 `nh3` 的 `html5ever`）重讀引用片段，檢查：所有元素與屬性皆在允許清單內、無註解／DOCTYPE／處理指令、`a@href` 與 `img@src` 協定合法、每個 `style` 通過安全 CSS 檢查且為不動點、對片段重跑 `nh3.clean` 具冪等性，且輸出 `<img src="cid:...">` 集合與實際附上的 `inline_parts` 集合雙向相等（且皆為非 SVG 的 `image/*`）。
   - 任一檢查失敗則退回信庫純文字並說明原因。
5. **草稿排版與通知**：引用片段包在 `<div style="position:relative;overflow-x:auto;overflow-y:hidden">` 中接在回信之後；寄件設定字體只套在回信與引用標頭；無法引用時必須向 CLI/MCP 明確回報原因與 `quote_notice`。

## Rationale

- 允許清單（`nh3` + `tinycss2`）不依賴窮舉所有危險語法或繞過手法，未列入清單的標籤、屬性、CSS 宣告與協定一概不輸出，根本消除解析器差異與 CSS 逃逸類別的漏洞。
- 以 `html5lib` 作為獨立第二解析器驗證輸出與 `cid:` 附件集合雙向一致，確保清洗器與閘門之間沒有單一解析器盲點。
- **殘餘風險**：允許保留的行內 CSS（例如字型、顏色、表格邊框與 `padding`）在 Outlook Word 排版引擎中的實際視覺呈現未逐一實測驗證；外觀微調屬路線四／五已接受的範圍。
- **殘餘風險（罕見形狀，接受、不另處理）**：只有 `srcset`、沒有 `src` 的 `<img>` 不帶圖（`srcset` 不在允許清單）；`<select>` 拆殼後 `<optgroup label>` 的群組名稱不保留；同一個 Content-ID 在原信不同分支對到兩張不同的圖時視為歧義、兩張都不附（判斷不出寄件端顯示的是哪一張，寧可破圖也不附錯圖）。
- **`<pre>` 開頭空行**：HTML 解析會吃掉 `<pre>` 後的第一個換行，`nh3` 序列化時不補回，清洗兩次結果就不同；清洗器與閘門共用的 `_run_nh3_clean` 在 `<pre …>` 後緊接換行處補一個換行，維持冪等並保留原信的空行（真實信件抽樣中發現）。

## Consequences

- 擬回覆多一次 IMAP 往返（30 秒逾時）；伺服器不通時草稿照樣產生，只是改用純文字並標明。
- 原信的 `class`、`id`、`<style>` 區塊、Outlook 條件註解／VML 與背景圖不再保留，引用外觀以行內安全樣式與結構為主。
- D-20261105-1 其餘決定（信庫不存 HTML、表格保真三層）不變。
