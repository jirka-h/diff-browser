// Configuration injected by the server (see picker.html): initial panel
    // paths, the results-tree base URL used for shareable links, the compare
    // backend, and which optional integrations (shortener, /view proxy) are
    // available.
    const DIFF_BROWSER = window.DIFF_BROWSER;
    const initialBasePath = DIFF_BROWSER.initialBasePath;
    const initialTargetPath = DIFF_BROWSER.initialTargetPath;
    const uuidPattern = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
    const urlBasePath = window.location.pathname.replace(/\/$/, '');
    const BASE_REPORT_URL = DIFF_BROWSER.baseUrl;
    const shortenerEnabled = Boolean(DIFF_BROWSER.shortenerEnabled);

    // Canonicalize a virtual path: collapse '//', drop '.' segments, resolve
    // '..' against the root, keep the trailing slash of directories; root is
    // "". Mirrors _normalize_subpath() in the backend. Guards against the
    // './' prefix Apache puts on hrefs of ':'-containing names (run dirs all
    // have HH:MM:SS timestamps) and against paths pasted into the Load input.
    function normalizePath(path) {
      if (!path) return "";
      path = path.trim();
      if (!path) return "";
      const trailing = path.endsWith("/");
      const parts = [];
      for (const seg of path.split("/")) {
        if (seg === "" || seg === ".") continue;
        if (seg === "..") { parts.pop(); continue; }
        parts.push(seg);
      }
      if (!parts.length) return "";
      return "/" + parts.join("/") + (trailing ? "/" : "");
    }

    // Show the tail of a long path (the most distinguishing part) instead of
    // the head whenever the field isn't focused for editing.
    function scrollInputToEnd(input) {
      requestAnimationFrame(() => { input.scrollLeft = input.scrollWidth; });
    }
    // --- Busy cursor ---
    // Listing a directory can take seconds (the slowest tree dirs take
    // ~2 s to serve), and a silent panel reads as a dead tool. Show
    // cursor: progress while any panel load is in flight. Counted, not
    // boolean: loads nest (Apply Structure probes fallback paths and
    // every probe ends in a full loadList), so the busy state must
    // survive until the outermost operation finishes. busyEnd guards
    // against underflow so a stray extra call cannot wedge the cursor.
    let busyCount = 0;
    function busyStart() {
      busyCount++;
      document.body.classList.add("busy");
    }
    function busyEnd() {
      busyCount = Math.max(0, busyCount - 1);
      if (!busyCount) document.body.classList.remove("busy");
    }
    let baseSelection = null;
    let targetSelection = null;
    // Entry NAME of the current selection in each panel, kept in parallel
    // with the URL (used for auto-selection after Apply Structure: the
    // mirrored panel selects the same file when it exists at the mirrored
    // path). PENDING_SELECT is a one-shot request consumed by the next
    // renderListing of that panel.
    let baseSelectionName = null;
    let targetSelectionName = null;
    const PENDING_SELECT = { base: null, target: null };
    let currentBasePath = "";
    let currentTargetPath = "";
    // Navigation history
    let baseHistory = [];
    let targetHistory = [];
    let baseHistoryIndex = -1;
    let targetHistoryIndex = -1;
    const HISTORY_LIMIT = 10;
    function updateNavButtons() {
      document.getElementById("base-go-back").disabled = baseHistoryIndex <= 0;
      document.getElementById("base-go-forward").disabled = baseHistoryIndex >= baseHistory.length - 1;
      document.getElementById("target-go-back").disabled = targetHistoryIndex <= 0;
      document.getElementById("target-go-forward").disabled = targetHistoryIndex >= targetHistory.length - 1;
    }
    function pushToHistory(arr, indexRef, path) {
      // indexRef is an object { idx: number } so we can update it by reference
      // but JS objects are not used elsewhere here; simpler to return new index instead.
      arr = arr.slice(0, indexRef + 1);
      arr.push(path);
      if (arr.length > HISTORY_LIMIT) arr.shift();
      return { arr, newIndex: arr.length - 1 };
    }
    function pushHistory(isBase, path) {
      if (isBase) {
        if (baseHistoryIndex === -1 || baseHistory[baseHistoryIndex] !== path) {
          const res = pushToHistory(baseHistory, baseHistoryIndex, path);
          baseHistory = res.arr;
          baseHistoryIndex = res.newIndex;
        }
      } else {
        if (targetHistoryIndex === -1 || targetHistory[targetHistoryIndex] !== path) {
          const res = pushToHistory(targetHistory, targetHistoryIndex, path);
          targetHistory = res.arr;
          targetHistoryIndex = res.newIndex;
        }
      }
      updateNavButtons();
    }
    function extractUuidAndPaths(path) {
      const match = path.match(uuidPattern);
      if (!match) return { pathBeforeUuid: null, uuid: null, pathAfterUuid: null };
      const uuidStart = path.indexOf(match[0]);
      const uuidEnd = uuidStart + match[0].length;
      return {
        pathBeforeUuid: path.substring(0, uuidStart),
        uuid: match[0],
        pathAfterUuid: path.substring(uuidEnd)
      };
    }
    function updateSyncStructureButtons() {
    const baseData = extractUuidAndPaths(currentBasePath);
    const targetData = extractUuidAndPaths(currentTargetPath);
    const baseBtn = document.getElementById("sync-structure-base-btn");
    const targetBtn = document.getElementById("sync-structure-target-btn");

    // "Apply Target Structure": applies Target’s structure to Base
    // Enable if both sides have UUIDs
    const canApplyTargetStructure =
        Boolean(baseData.uuid) && Boolean(targetData.uuid)

    // "Apply Base Structure": applies Base’s structure to Target
    // Enable if both sides have UUIDs
    const canApplyBaseStructure =
        Boolean(baseData.uuid) && Boolean(targetData.uuid)

    baseBtn.disabled = !canApplyTargetStructure;
    targetBtn.disabled = !canApplyBaseStructure;
    }

    // --- File filter (mc-style) ---
    // Each panel has its own filter. The pin button is the scope switch:
    //   unpinned (default): the filter belongs to the current directory --
    //     remembered per path, cleared when navigating into a directory that
    //     has not used one, and restored automatically when coming back
    //     (history buttons, "..", or any other navigation).
    //   pinned: the filter is global for the panel and survives navigation.
    // The link button mirrors the filter text between the two panels so one
    // keystroke filters both sides of a comparison.
    const FILTER = {
      base: { text: "", pinned: false, byPath: {}, inputId: "base-filter-input", countId: "base-filter-count", pinId: "base-filter-pin", listId: "base-list" },
      target: { text: "", pinned: false, byPath: {}, inputId: "target-filter-input", countId: "target-filter-count", pinId: "target-filter-pin", listId: "target-list" }
    };
    let filtersLinked = false;

    // Names present in each panel's last rendered listing of its current
    // directory, for the reload button's new-entry highlight. Null while the
    // directory has not been rendered yet: the highlight only fires when a
    // reload of the same directory brings entries not seen in the previous
    // listing -- never on navigation or first load.
    const LAST_NAMES = { base: null, target: null };

    // Per-panel sort state ("name" | "size" | "mtime", 1 asc /
    // -1 desc) and the last fetched items per panel, kept so sort-header
    // clicks can re-render the listing without a refetch.
    const SORT = {
      base: { key: "name", dir: 1 },
      target: { key: "name", dir: 1 }
    };
    const LAST_ITEMS = { base: null, target: null };


    function currentPathFor(side) {
      return side === "base" ? currentBasePath : currentTargetPath;
    }

    // Case-insensitive substring, or a full-name glob when '*'/'?' are used
    // ("*rc2*" behaves like a substring match, "*.log" like a suffix match).
    // The glob is matched with the classic two-pointer wildcard algorithm
    // below rather than a compiled RegExp: it needs no backslash escapes,
    // so the Python string template this JS is embedded in cannot mangle
    // it. (A RegExp-based approach shipped with collapsed backslashes and
    // its resulting SyntaxError killed the whole script.)
    function filterMatcher(text) {
      const t = (text || "").trim();
      if (!t) return null;
      if (!/[*?]/.test(t)) {
        const lower = t.toLowerCase();
        return (name) => name.toLowerCase().includes(lower);
      }
      const pat = t.toLowerCase();
      return (name) => globMatch(pat, name.toLowerCase());
    }

    // Wildcard match: '*' = any run of chars, '?' = exactly one char, greedy
    // with backtracking to the last '*'. No regexes, no escape sequences.
    function globMatch(pattern, str) {
      let p = 0, s = 0, starP = -1, starS = 0;
      while (s < str.length) {
        if (p < pattern.length && (pattern[p] === "?" || pattern[p] === str[s])) {
          p++; s++;
        } else if (p < pattern.length && pattern[p] === "*") {
          starP = p++;
          starS = s;
        } else if (starP !== -1) {
          p = starP + 1;
          s = ++starS;
        } else {
          return false;
        }
      }
      while (p < pattern.length && pattern[p] === "*") p++;
      return p === pattern.length;
    }

    function applyFilter(side) {
      const st = FILTER[side];
      const matcher = filterMatcher(st.text);
      const rows = document.getElementById(st.listId).getElementsByClassName("list-item");
      let shown = 0;
      for (let i = 0; i < rows.length; i++) {
        const ok = !matcher || matcher(rows[i].dataset.name || "");
        rows[i].style.display = ok ? "" : "none";
        if (ok) shown++;
      }
      document.getElementById(st.countId).textContent =
        (matcher && rows.length) ? (shown + " / " + rows.length) : "";
      document.getElementById(st.inputId).classList.toggle("active", Boolean(matcher));
    }

    function onFilterInput(side) {
      const st = FILTER[side];
      st.text = document.getElementById(st.inputId).value;
      st.byPath[currentPathFor(side)] = st.text;
      applyFilter(side);
      if (filtersLinked) {
        const other = side === "base" ? "target" : "base";
        const ost = FILTER[other];
        ost.text = st.text;
        ost.byPath[currentPathFor(other)] = ost.text;
        document.getElementById(ost.inputId).value = st.text;
        applyFilter(other);
      }
    }

    function toggleFilterPin(side) {
      const st = FILTER[side];
      st.pinned = !st.pinned;
      document.getElementById(st.pinId).classList.toggle("active", st.pinned);
      if (!st.pinned) {
        // Adopt the current text as this directory's filter so unpinning
        // does not change what is on screen right now.
        st.byPath[currentPathFor(side)] = st.text;
      }
    }

    function toggleFilterLink(side) {
      filtersLinked = !filtersLinked;
      document.getElementById("base-filter-link").classList.toggle("active", filtersLinked);
      document.getElementById("target-filter-link").classList.toggle("active", filtersLinked);
      if (filtersLinked) {
        // Mirror the filter of the panel whose button was clicked to the
        // other panel right away.
        const other = side === "base" ? "target" : "base";
        const ost = FILTER[other];
        ost.text = FILTER[side].text;
        ost.byPath[currentPathFor(other)] = ost.text;
        document.getElementById(ost.inputId).value = ost.text;
        applyFilter(other);
      }
    }

    async function loadList(target, path, listId, pathId, isBase) {
      // Canonical form: either "" (root) or "/a/b/" with a trailing slash,
      // so the ".." segment math below always operates on clean paths.
      path = normalizePath(path);
      if (path && !path.endsWith("/")) path += "/";
      const prevPath = isBase ? currentBasePath : currentTargetPath;
      // Reloading the same directory (Reload button, or Load on an unchanged
      // input) must not add a duplicate browser-history entry and keeps the
      // list's scroll position; navigating elsewhere resets both.
      const isReload = prevPath === path;
      const scrollAnchor = document.getElementById(listId);
      const savedScroll = scrollAnchor ? scrollAnchor.scrollTop : 0;
      if (isBase) {
        currentBasePath = path;
      } else {
        currentTargetPath = path;
      }
      // Resolve this panel's filter for the directory being loaded: pinned
      // filters persist across navigation; per-directory filters are looked
      // up from the memory of what was last used in this exact directory
      // (empty when first visited), so diving in starts unfiltered and going
      // back restores the filter that was in effect there.
      const fside = isBase ? "base" : "target";
      const fst = FILTER[fside];
      if (!fst.pinned) {
        fst.text = fst.byPath[path] || "";
      }
      document.getElementById(fst.inputId).value = fst.text;
      if (!isReload) {
        // Fresh directory: the previous listing's contents are irrelevant.
        LAST_NAMES[fside] = null;
      }
      // push to history (safe)
      pushHistory(isBase, path);
      updateSyncStructureButtons();
      const url = new URL(window.location);
      url.searchParams.set('base', currentBasePath);
      url.searchParams.set('target', currentTargetPath);
      if (isReload) {
        // Same view again (reload): rewrite the current history entry
        // instead of piling up identical ones for the browser Back button.
        window.history.replaceState({}, '', url);
      } else {
        window.history.pushState({}, '', url);
      }
      const inputId = isBase ? "base-path-input" : "target-path-input";
      const pathInput = document.getElementById(inputId);
      pathInput.value = path;
      scrollInputToEnd(pathInput);
      const displayId = isBase ? "base-path" : "target-path";
      const displayDiv = document.getElementById(displayId);
      if (displayDiv) {
        // Show the archive '!' boundary as a visible separator; the path
        // input keeps the raw form.
        displayDiv.textContent = path.replace(/!/g, " \u21B3 ");
      }
      // Panel copy/shortlink buttons make no sense inside an archive:
      // the panel path is not a tree URL there (member URLs also rot
      // after cache eviction; comparisons still work because both sides
      // are warm at compare time).
      const inArchive = path.indexOf("!") >= 0;
      for (const id of [isBase ? "base-copy-btn" : "target-copy-btn",
                         isBase ? "base-shortlink-btn" : "target-shortlink-btn"]) {
        const btn = document.getElementById(id);
        if (btn) btn.style.display = inArchive ? "none" : "";
      }
      busyStart();
      try {
        const res = await fetch(`${urlBasePath}/list?path=${encodeURIComponent(path)}`);
        if (!res.ok) {
          throw new Error(`HTTP error! status: ${res.status}`);
        }
        let items = await res.json();
        console.log("Got items:", items);
        const div = document.getElementById(listId);
        if (!div) {
          throw new Error("List container not found");
        }
        if (items.error) {
          div.innerHTML = "<p style='color:red'><strong>Backend Error:</strong> " + items.error + "</p>";
          if (path) {
            const upPath = path.split("/").slice(0, -2).join("/") + "/";
            const up = document.createElement("a");
            up.textContent = "⬆️ ..";
            up.onclick = () => loadList(target, upPath, listId, pathId, isBase);
            div.appendChild(up);
          }
          applyFilter(fside);
          return;
        }
        if (!Array.isArray(items)) {
          items = [];
        }
        LAST_ITEMS[fside] = items;
        // Diff against the previous listing of this same directory (reload):
        // names not present before get the green new-entry flash. Null on
        // first render or navigation -- nothing is "new" then.
        const prevNames = LAST_NAMES[fside];
        const newNames = prevNames ? new Set(items.filter(it => !prevNames.has(it.name)).map(it => it.name)) : null;
        renderListing(fside, items, path, newNames, isReload ? savedScroll : 0);
      } catch (error) {
        console.error("Error loading list:", error);
        const div = document.getElementById(listId);
        div.innerHTML = "<p style='color:red'><strong>Error:</strong> " + error.message + "</p><p style='font-size:0.9em;'>Use the Reload, Back, Sync or Root buttons above to continue.</p>";
        applyFilter(fside);
      } finally {
        busyEnd();
      }
    }

    // Render one panel's listing into its list container: the ".." parent
    // link, the entries sorted by the panel's current sort state, then the
    // filter pass and scroll restore. Split out of loadList so
    // sort-header clicks can re-render the already-fetched items without
    // refetching.
    function renderListing(side, items, path, newNames, savedScroll) {
      const listId = side + "-list";
      const pathId = side + "-path";
      const isBase = side === "base";
      const div = document.getElementById(listId);
      div.innerHTML = "";
      const appendUpLink = () => {
        if (!path) return;
        const upPath = path.split("/").slice(0, -2).join("/") + "/";
        const up = document.createElement("a");
        up.textContent = "⬆️ ..";
        up.onclick = () => loadList(side, upPath, listId, pathId, isBase);
        div.appendChild(up);
      };
      if (!items.length) {
        div.innerHTML += "<p style='color:orange'><strong>No items found</strong></p>";
        // Remember the directory as empty so a reload that finds new
        // entries flags every one of them as freshly landed.
        LAST_NAMES[side] = new Set();
        appendUpLink();
        applyFilter(side);
        return;
      }
      appendUpLink();
      LAST_NAMES[side] = new Set(items.map(it => it.name));
      // Rows are built in SORT order; remember each row by entry name so
      // the auto-selection below can address the rendered row directly:
      // indexing the unsorted items array against the sorted DOM rows
      // highlighted the wrong entry whenever the sort is not the raw
      // order (directories-on-top, date, size).
      const sortedItems = sortItems(items, SORT[side]);
      const rowByName = {};
      for (const item of sortedItems) {
        const row = document.createElement("div");
        row.className = "list-item";
        // Entry name for the client-side filter (see applyFilter).
        row.dataset.name = item.name;
        rowByName[item.name] = row;
        if (newNames && newNames.has(item.name)) {
          row.classList.add("new-entry");
        }
        // Archive-internal entries carry relative member?... URLs the
        // app serves itself; prefix them with the app base. Tree entries
        // keep their absolute URLs.
        const absUrl = (item.full_url && item.full_url.indexOf("http") !== 0)
            ? `${urlBasePath}/${item.full_url}` : item.full_url;
        const isMember = item.path.indexOf("!") >= 0;
        const isArchive = !item.is_dir && browsableArchivePattern.test(item.full_url || "");
        const a = document.createElement("a");
        a.textContent = (item.is_dir ? "📁 " : item.symlink ? "⛓ "
                        : isArchive ? "📦 " : "📄 ") + item.name;
        a.title = item.name + (
            isArchive ? " (double-click to browse inside this archive)"
            : item.symlink ? " (dead link: target not captured)"
            : !item.is_dir ? " (double-click to open in the viewer)"
            : "");
        // Selection and navigation are row-level so the click target spans
        // the whole line (name, size and date columns), as it did before
        // the metadata columns were added; the per-row copy/short-link
        // buttons stop propagation and keep their own actions.
        row.onclick = () => {
          if (item.is_dir) {
            loadList(side, item.path, listId, pathId, isBase);
          } else if (!item.full_url) {
            // Symlink members are dead links (their targets were never
            // captured): listed, but not selectable or openable.
            return;
          } else {
            if (isBase) {
              if (baseSelection === absUrl) {
                baseSelection = null;
                baseSelectionName = null;
                row.style.backgroundColor = "";
              } else {
                const rows = document.getElementById(listId).getElementsByClassName("list-item");
                for (let i = 0; i < rows.length; i++) {
                  rows[i].style.backgroundColor = "";
                }
                baseSelection = absUrl;
                baseSelectionName = item.name;
                row.style.backgroundColor = "#cdf";
              }
            } else {
              if (targetSelection === absUrl) {
                targetSelection = null;
                targetSelectionName = null;
                row.style.backgroundColor = "";
              } else {
                const rows = document.getElementById(listId).getElementsByClassName("list-item");
                for (let i = 0; i < rows.length; i++) {
                  rows[i].style.backgroundColor = "";
                }
                targetSelection = absUrl;
                targetSelectionName = item.name;
                row.style.backgroundColor = "#cdf";
              }
            }
          }
        };
        row.ondblclick = () => {
          if (item.is_dir) return;
          // Archives are enterable: browse their members virtually.
          if (isArchive) {
            loadList(side, item.path + "!", listId, pathId, isBase);
            return;
          }
          if (!item.full_url) return;
          // Through /view when the proxy is enabled: content types come
          // back normalized (logs as text/plain, .gz decompressed).
          // Archive members always go through /view (it decompresses
          // their .gz siblings too); the raw tree URL otherwise.
          if (DIFF_BROWSER.viewProxyEnabled || isMember) {
            window.open(`${urlBasePath}/view?url=` + encodeURIComponent(absUrl), '_blank');
          } else {
            window.open(item.full_url, '_blank');
          }
        };
        // Rich-text anchor name: bare name for files, "<name> dir" for
        // directories so a pasted link says what it points at.
        const itemLinkName = item.is_dir ? item.name + " dir" : item.name;
        // The copy button only exists outside archives (member URLs are
        // not shareable), so its setup is guarded like the short-link
        // button's below.
        const itemCopyBtn = isMember ? null : document.createElement("button");
        if (itemCopyBtn) {
          itemCopyBtn.className = "list-icon-btn";
          itemCopyBtn.title = "Copy as a rich-text link named after this entry (right-click: plain URL)";
          itemCopyBtn.textContent = "📋";
          itemCopyBtn.onclick = (e) => {
            e.stopPropagation();
            copyLink(item.full_url, itemLinkName, itemCopyBtn);
          };
          itemCopyBtn.oncontextmenu = (e) => {
            e.preventDefault();
            e.stopPropagation();
            copyText(item.full_url, itemCopyBtn);
          };
        }
        // The short-link button only exists when a shortener is configured.
        const itemShortBtn = (isMember || !shortenerEnabled) ? null : document.createElement("button");
        if (itemShortBtn) {
          itemShortBtn.className = "list-icon-btn";
          itemShortBtn.title = "Create a short link, copied as rich text (right-click: plain URL)";
          itemShortBtn.textContent = "🔗";
          itemShortBtn.onclick = (e) => {
            e.stopPropagation();
            shortenAndCopy(item.full_url, itemLinkName, itemShortBtn, true);
          };
          itemShortBtn.oncontextmenu = (e) => {
            e.preventDefault();
            e.stopPropagation();
            shortenAndCopy(item.full_url, itemLinkName, itemShortBtn, false);
          };
        }
        // Size / changed-date columns, blank when the listing
        // carried no metadata (directories have no size; table-less
        // listings have neither). The exact byte count shows on hover.
        const sizeSpan = document.createElement("span");
        sizeSpan.className = "item-size";
        sizeSpan.textContent = item.size_human || "";
        if (item.size_bytes != null) {
          sizeSpan.title = item.size_bytes.toLocaleString() + " bytes";
        }
        const mtimeSpan = document.createElement("span");
        mtimeSpan.className = "item-mtime";
        mtimeSpan.textContent = item.mtime ? item.mtime.replace("T", " ") : "";
        if (item.mtime) {
          // The full listing timestamp on hover: the native tooltip is
          // instant (no request) and renders in the browser's regular-
          // size font, nicely readable next to the small monospace
          // column.
          mtimeSpan.title = "Changed: " + item.mtime.replace("T", " ");
        }
        row.appendChild(a);
        row.appendChild(sizeSpan);
        row.appendChild(mtimeSpan);
        if (itemCopyBtn) row.appendChild(itemCopyBtn);
        if (itemShortBtn) row.appendChild(itemShortBtn);
        div.appendChild(row);
      }
      // One-shot auto-selection (Apply Structure): the other panel had a
      // file selected; select the same name in THIS listing when it
      // exists as a regular file, mirroring the selection along with the
      // structure. Consumed whether or not it matches.
      let pendingSelectRow = null;
      if (PENDING_SELECT[side]) {
        const wanted = PENDING_SELECT[side];
        PENDING_SELECT[side] = null;
        const wantedRow = rowByName[wanted];
        // Select when the name exists in this listing as a regular,
        // openable file (directories are navigation; symlinks are dead
        // links); looked up among the rendered rows so the highlight and
        // the selection always agree regardless of the active sort.
        const wantedItem = sortedItems.find(
            (it) => it.name === wanted && it.full_url && !it.is_dir);
        if (wantedRow && wantedItem) {
          const absUrl = (wantedItem.full_url.indexOf("http") !== 0)
              ? `${urlBasePath}/${wantedItem.full_url}` : wantedItem.full_url;
          const rows = div.getElementsByClassName("list-item");
          for (let i = 0; i < rows.length; i++) {
            rows[i].style.backgroundColor = "";
          }
          if (isBase) {
            baseSelection = absUrl;
            baseSelectionName = wantedItem.name;
          } else {
            targetSelection = absUrl;
            targetSelectionName = wantedItem.name;
          }
          wantedRow.style.backgroundColor = "#cdf";
          pendingSelectRow = wantedRow;
        }
      }
      applyFilter(side);
      if (savedScroll) {
        // Stay where the eye was: a reload must not jump the list to top.
        div.scrollTop = savedScroll;
      }
      // Scroll the auto-selected entry into view (after the filter pass:
      // a pinned filter can hide it, and then there is nothing to show),
      // and AFTER the reload-position restore above: when Apply Structure
      // lands on the directory the panel is already in, the reload keeps
      // the old scroll position; restoring it after the auto-selection
      // scroll dragged the list back down, so upward autoscroll never
      // happened. The auto-selection always wins.
      if (pendingSelectRow && pendingSelectRow.style.display !== "none") {
        // Centered rather than nearest so the selection lands mid-list
        // with context around it; with 'nearest' a below-the-fold hit
        // would hug the list's bottom edge.
        pendingSelectRow.scrollIntoView({ block: "center" });
      }
    }
    async function loadListWithFallback(target, path, listId, pathId, isBase, basePath, pathAfterUuid) {
      busyStart();
      try {
        try {
          const res = await fetch(`${urlBasePath}/list?path=${encodeURIComponent(path)}`);
          if (res.ok) {
            loadList(target, path, listId, pathId, isBase);
            return;
          }
        } catch (error) {
          console.log("Path not found, trying fallback...");
        }
        // Try progressively shorter paths by removing path segments
        const segments = pathAfterUuid.split("/").filter(s => s);
        for (let i = segments.length - 1; i >= 0; i--) {
          const fallbackPath = segments.slice(0, i).join("/");
          const tryPath = basePath + (fallbackPath ? fallbackPath + "/" : "");
          console.log("Trying fallback: " + tryPath);
          try {
            const res = await fetch(`${urlBasePath}/list?path=${encodeURIComponent(tryPath)}`);
            if (res.ok) {
              console.log("Fallback succeeded: " + tryPath);
              loadList(target, tryPath, listId, pathId, isBase);
              return;
            }
          } catch (error) {
            continue;
          }
        }
        // Last resort: try just the base path with UUID
        console.log("All fallbacks failed, trying base path: " + basePath);
        loadList(target, basePath, listId, pathId, isBase);
      } finally {
        busyEnd();
      }
    }
    loadList("base", initialBasePath, "base-list", "base-path", true);
    loadList("target", initialTargetPath, "target-list", "target-path", false);


    // Ensure Apply Structure buttons are enabled on initial load
    currentBasePath = initialBasePath;
    currentTargetPath = initialTargetPath;
    updateSyncStructureButtons();

    document.getElementById("base-root-btn").onclick = () => {
      loadList("base", "", "base-list", "base-path", true);
    };
    document.getElementById("target-root-btn").onclick = () => {
      loadList("target", "", "target-list", "target-path", false);
    };
    // The sync buttons copy one panel's path to the other; the sort mode
    // comes along, so both panels list the same directory in the same
    // order and their rows line up for visual comparison.
    document.getElementById("sync-base-btn").onclick = () => {
      SORT.base = { key: SORT.target.key, dir: SORT.target.dir };
      updateSortHeaders("base");
      loadList("base", currentTargetPath, "base-list", "base-path", true);
    };
    document.getElementById("sync-target-btn").onclick = () => {
      SORT.target = { key: SORT.base.key, dir: SORT.base.dir };
      updateSortHeaders("target");
      loadList("target", currentBasePath, "target-list", "target-path", false);
    };
    // History navigation
    document.getElementById("base-go-back").onclick = () => {
      if (baseHistoryIndex > 0) {
        baseHistoryIndex--;
        loadList("base", baseHistory[baseHistoryIndex], "base-list", "base-path", true);
      }
      updateNavButtons();
    };
    document.getElementById("base-go-forward").onclick = () => {
      if (baseHistoryIndex < baseHistory.length - 1) {
        baseHistoryIndex++;
        loadList("base", baseHistory[baseHistoryIndex], "base-list", "base-path", true);
      }
      updateNavButtons();
    };
    document.getElementById("target-go-back").onclick = () => {
      if (targetHistoryIndex > 0) {
        targetHistoryIndex--;
        loadList("target", targetHistory[targetHistoryIndex], "target-list", "target-path", false);
      }
      updateNavButtons();
    };
    document.getElementById("target-go-forward").onclick = () => {
      if (targetHistoryIndex < targetHistory.length - 1) {
        targetHistoryIndex++;
        loadList("target", targetHistory[targetHistoryIndex], "target-list", "target-path", false);
      }
      updateNavButtons();
    };
    document.getElementById("base-path-load").onclick = () => {
      const newPath = document.getElementById("base-path-input").value.trim();
      loadList("base", newPath, "base-list", "base-path", true);
    };
    document.getElementById("target-path-load").onclick = () => {
      const newPath = document.getElementById("target-path-input").value.trim();
      loadList("target", newPath, "target-list", "target-path", false);
    };
    document.getElementById("base-path-input").addEventListener("keypress", (e) => {
      if (e.key === "Enter") {
        document.getElementById("base-path-load").click();
      }
    });
    document.getElementById("target-path-input").addEventListener("keypress", (e) => {
      if (e.key === "Enter") {
        document.getElementById("target-path-load").click();
      }
    });
    [document.getElementById("base-path-input"), document.getElementById("target-path-input")].forEach(input => {
      input.addEventListener("blur", () => scrollInputToEnd(input));
    });
    // Filter wiring: live filtering as you type; Esc clears (mc-style).
    for (const side of ["base", "target"]) {
      const st = FILTER[side];
      const input = document.getElementById(st.inputId);
      input.addEventListener("input", () => onFilterInput(side));
      input.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
          input.value = "";
          onFilterInput(side);
        }
      });
      document.getElementById(st.pinId).onclick = () => toggleFilterPin(side);
    }
    document.getElementById("base-filter-link").onclick = () => toggleFilterLink("base");
    document.getElementById("target-filter-link").onclick = () => toggleFilterLink("target");
    // Panel reload: re-fetch one panel's current directory, ignoring any
    // unloaded edits in the path input. Keeps the filter (per-path memory),
    // the scroll position and both histories; entries that landed since the
    // last listing flash green.
    async function reloadPanel(side) {
      const btn = document.getElementById(side + "-reload-btn");
      btn.disabled = true;
      btn.classList.add("spinning");
      try {
        await loadList(side, currentPathFor(side), side + "-list", side + "-path", side === "base");
      } finally {
        btn.disabled = false;
        btn.classList.remove("spinning");
      }
    }
    document.getElementById("base-reload-btn").onclick = () => reloadPanel("base");
    document.getElementById("target-reload-btn").onclick = () => reloadPanel("target");

    // --- Column sorting ---
    // Sort keys: name via localeCompare; size_bytes numerically; mtime as
    // ISO strings (fixed format, so lexicographic order is chronological).
    // Directories always group at the top, for every column and both
    // directions (mc / Explorer convention; ".." is a separate anchor above
    // them). Within each group the active column applies; null metadata
    // (directories have no size; table-less listings have neither) sorts
    // last within its group regardless of direction; ties fall back to the
    // name. Returns a sorted copy; the input array is untouched.
    function sortItems(items, sort) {
      const cmp = (a, b) => {
        if (sort.key === "name") return a.name.localeCompare(b.name) * sort.dir;
        const av = sort.key === "size" ? a.size_bytes : a.mtime;
        const bv = sort.key === "size" ? b.size_bytes : b.mtime;
        if (av == null && bv == null) return a.name.localeCompare(b.name);
        if (av == null) return 1;
        if (bv == null) return -1;
        if (av === bv) return a.name.localeCompare(b.name);
        return (av < bv ? -1 : 1) * sort.dir;
      };
      const dirs = items.filter(it => it.is_dir);
      const files = items.filter(it => !it.is_dir);
      return dirs.sort(cmp).concat(files.sort(cmp));
    }

    function updateSortHeaders(side) {
      const st = SORT[side];
      for (const key of ["name", "size", "mtime"]) {
        const btn = document.getElementById(side + "-hdr-" + key);
        const active = st.key === key;
        btn.classList.toggle("active", active);
        btn.textContent = btn.dataset.label + (active ? (st.dir === 1 ? " ▲" : " ▼") : "");
      }
    }

    // Re-render the panel's current items under the new sort, keeping the
    // filter and scroll position; no refetch, no history entry, nothing
    // flashes as new.
    function resortPanel(side) {
      if (!LAST_ITEMS[side]) return;
      renderListing(side, LAST_ITEMS[side], currentPathFor(side), null,
                    document.getElementById(side + "-list").scrollTop);
    }

    for (const side of ["base", "target"]) {
      for (const key of ["name", "size", "mtime"]) {
        document.getElementById(side + "-hdr-" + key).onclick = () => {
          const st = SORT[side];
          if (st.key === key) {
            // Same column: toggle ascending/descending.
            st.dir = -st.dir;
          } else {
            st.key = key;
            st.dir = 1;
          }
          updateSortHeaders(side);
          resortPanel(side);
        };
      }
      updateSortHeaders(side);
    }
    document.getElementById("sync-structure-base-btn").onclick = () => {
      const baseData = extractUuidAndPaths(currentBasePath);
      const targetData = extractUuidAndPaths(currentTargetPath);
      // Mirror Target's file selection along with its structure.
      if (targetSelectionName) {
        PENDING_SELECT.base = targetSelectionName;
      }
      if (baseData.uuid && targetData.uuid) {
        const newBasePath = baseData.pathBeforeUuid + baseData.uuid + "/";
        // Handle empty or non-existent pathAfterUuid
        const pathAfterUuid = targetData.pathAfterUuid 
          ? (targetData.pathAfterUuid.startsWith("/") 
            ? targetData.pathAfterUuid.substring(1) 
            : targetData.pathAfterUuid)
          : "";
        const tryPath = newBasePath + pathAfterUuid;
        loadListWithFallback("base", tryPath, "base-list", "base-path", true, newBasePath, pathAfterUuid);
      }
    };
    document.getElementById("sync-structure-target-btn").onclick = () => {
      const baseData = extractUuidAndPaths(currentBasePath);
      const targetData = extractUuidAndPaths(currentTargetPath);
      // Mirror Base's file selection along with its structure: when Base
      // has a file selected, Target selects the same file if it exists
      // at the mirrored path (one-shot; consumed by the next listing).
      if (baseSelectionName) {
        PENDING_SELECT.target = baseSelectionName;
      }
      if (targetData.uuid && baseData.uuid) {
        const newTargetPath = targetData.pathBeforeUuid + targetData.uuid + "/";
        // Handle empty or non-existent pathAfterUuid
        const pathAfterUuid = baseData.pathAfterUuid 
          ? (baseData.pathAfterUuid.startsWith("/") 
            ? baseData.pathAfterUuid.substring(1) 
            : baseData.pathAfterUuid)
          : "";
        const tryPath = newTargetPath + pathAfterUuid;
        loadListWithFallback("target", tryPath, "target-list", "target-path", false, newTargetPath, pathAfterUuid);
      }
    };
    // --- Smart compare ----------------------------------------------------
    // One button, routed by content: images get the interactive viewer,
    // archives and containers get the rich comparison (a text diff of an
    // archive is meaningless), everything else gets the built-in
    // side-by-side text diff, or the configured external backend.
    // Right-click forces the rich comparison, the same modifier the
    // copy/short-link buttons use for their alternate action.
    const imageExtPattern = /\.(png|jpe?g|gif|bmp|webp|svg)(\?.*)?$/i;
    const richCompareAvailable = Boolean(DIFF_BROWSER.diffoscopeAvailable);
    const archivePattern = /\.(tar(\.(gz|bz2|xz|zst))?|tgz|txz|zip|xz|rpm|iso|squashfs)$/i;
    // The subset the app can actually browse into: the archive cache
    // supports the tar family (compressed or not). Broader container
    // types (zip, rpm, iso, bare xz) still compare via diffoscope on
    // selection, but double-click opens them as files instead of trying
    // to enter and failing with a backend error.
    const browsableArchivePattern = /\.(tar(\.(gz|bz2|xz))?|tgz|txz|tbz2)$/i;
    function richCompareUrl() {
      return `${urlBasePath}/diffoscope?url1=` + encodeURIComponent(baseSelection) +
             "&url2=" + encodeURIComponent(targetSelection);
    }
    function requireSelections() {
      if (!baseSelection || !targetSelection) {
        alert("Please select both Base and Target files.");
        return false;
      }
      return true;
    }
    const compareBtn = document.getElementById("compare-btn");
    compareBtn.onclick = () => {
      if (!requireSelections()) return;
      if (imageExtPattern.test(baseSelection) && imageExtPattern.test(targetSelection)) {
        const url = `${urlBasePath}/image-compare?base=` + encodeURIComponent(baseSelection) +
                    "&target=" + encodeURIComponent(targetSelection);
        window.open(url, '_blank');
        return;
      }
      // Archives and other containers have no useful text diff: when the
      // rich comparison is available, it takes over for them.
      if (richCompareAvailable && archivePattern.test(baseSelection) && archivePattern.test(targetSelection)) {
        window.open(richCompareUrl(), '_blank');
        return;
      }
      // The compare backend is configuration: the built-in /diff endpoint
      // on this app, an external diff web service handed the two URLs, or
      // diffoscope for everything when selected and available.
      if (DIFF_BROWSER.diffBackend === "diffoscope" && richCompareAvailable) {
        window.open(richCompareUrl(), '_blank');
        return;
      }
      let diffUrl;
      if (DIFF_BROWSER.diffBackend === "external" && DIFF_BROWSER.externalDiffUrl) {
        diffUrl = DIFF_BROWSER.externalDiffUrl + "?url1=" + encodeURIComponent(baseSelection) +
                  "&url2=" + encodeURIComponent(targetSelection);
      } else {
        diffUrl = `${urlBasePath}/diff?url1=` + encodeURIComponent(baseSelection) +
                  "&url2=" + encodeURIComponent(targetSelection);
      }
      window.open(diffUrl, '_blank');
    };
    // Right-click: force the rich comparison regardless of the routing.
    compareBtn.oncontextmenu = (e) => {
      e.preventDefault();
      if (!requireSelections()) return;
      if (richCompareAvailable) {
        window.open(richCompareUrl(), '_blank');
      } else {
        alert("The rich comparison (diffoscope) is not available on this server.");
      }
    };

    // --- Link copies: rich text on left click, plain URL on right click ------
    // Left click writes a text/html clipboard flavor (<a href="URL">Name</a>)
    // plus the bare URL as the text/plain flavor, so pasting into
    // Jira/Confluence/email keeps a human-readable name while pasting into a
    // terminal still yields the URL. Right click (contextmenu) copies only
    // the plain URL. Where the async clipboard API's ClipboardItem is
    // unavailable (old browsers, insecure context), left click degrades to a
    // plain-URL copy.
    function escapeHtml(s) {
      return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
        .replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }
    async function writeRichText(url, name) {
      const html = '<a href="' + escapeHtml(url) + '">' + escapeHtml(name) + '</a>';
      await navigator.clipboard.write([new ClipboardItem({
        "text/html": new Blob([html], { type: "text/html" }),
        "text/plain": new Blob([url], { type: "text/plain" })
      })]);
    }
    function flashBtn(btn, mark) {
      const original = btn.textContent;
      btn.textContent = mark;
      setTimeout(() => { btn.textContent = original; }, 1200);
    }
    async function copyLink(url, name, btn) {
      try {
        await writeRichText(url, name);
        flashBtn(btn, "✓");
      } catch (e) {
        console.warn("Rich-text copy unavailable, falling back to plain URL:", e);
        await copyText(url, btn);
      }
    }
    async function shortenAndCopy(longUrl, name, btn, asRich) {
      const original = btn.textContent;
      btn.disabled = true;
      btn.textContent = "…";
      let url = longUrl;
      try {
        const res = await fetch(`${urlBasePath}/shorten?url=` + encodeURIComponent(longUrl));
        const data = await res.json();
        if (!res.ok || data.error) {
          throw new Error(data.error || ("HTTP " + res.status));
        }
        url = data.short_url;
      } catch (err) {
        console.error("Shorten failed:", err);
        alert("Could not create a short link (" + err.message + "). Copying the full URL instead.");
      }
      btn.textContent = original;
      if (asRich) {
        await copyLink(url, name, btn);
      } else {
        await copyText(url, btn);
      }
      setTimeout(() => { btn.disabled = false; }, 1200);
    }
    async function copyText(text, btn) {
      const original = btn.textContent;
      try {
        await navigator.clipboard.writeText(text);
        btn.textContent = "✓";
      } catch (e) {
        window.prompt("Copy this URL:", text);
      }
      setTimeout(() => { btn.textContent = original; }, 1200);
    }
    function fullUrlFor(relativePath) {
      // BASE_REPORT_URL ends with '/', so drop the path's leading '/' to
      // avoid a '.../testing//sched/...' double slash in copied links.
      return BASE_REPORT_URL + relativePath.replace(/^\//, "");
    }

    // --- Smart link names ------------------------------------------------------
    // Run directories on the reports tree encode the run as
    //   <kernel>_<date>_<time>_<workload params>
    // e.g. 6.12.0-271.3444_2893253074.el10.x86_64_2026-10-17_01:45:00_mg.D.x_2_instances_24_threads
    // and the host is the dotted FQDN path segment. Anything that does not
    // parse -- e.g. a panel parked at /sched/cputopo/ -- degrades to the raw
    // path, so a nonsensical comparison stays visible in the pasted name.
    const RUNDIR_RE = /^(.+?)[_ ](\d{4}-\d{2}-\d{2})(?:[_ ](\d{2}:\d{2}:\d{2}))?(?:[_ ](.*))?$/;
    const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
    const FQDN_RE = /^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$/;
    function trimArch(kernel) {
      return kernel.replace(/\.(x86_64|aarch64|ppc64le|s390x|riscv64)$/, "");
    }
    function parseSide(path) {
      const segs = path.split("/").filter(s => s && s !== ".");
      let host = null, hostIdx = -1;
      for (let i = 0; i < segs.length; i++) {
        if ((segs[i].match(/\./g) || []).length >= 2 && FQDN_RE.test(segs[i])) {
          host = segs[i];
          hostIdx = i;
          break;
        }
      }
      if (!host) {
        // UUID-keyed trees: the segment right before the UUID is the host.
        for (let i = 1; i < segs.length; i++) {
          if (UUID_RE.test(segs[i])) {
            host = segs[i - 1];
            hostIdx = i - 1;
            break;
          }
        }
      }
      let run = null;
      for (let i = hostIdx + 1; i < segs.length; i++) {
        const m = RUNDIR_RE.exec(segs[i]);
        if (m) {
          run = { kernel: m[1], date: m[2], time: m[3] || "", workload: m[4] || "" };
          break;
        }
      }
      return { host: host, hostShort: host ? host.split(".")[0] : null, run: run };
    }
    function rawPathName(path) {
      return path.replace(/\/+$/, "") || "results tree root";
    }
    function sideLead(side, path) {
      if (side.run && side.hostShort) {
        return (side.run.workload ? side.run.workload + " on " : "Results on ") + side.hostShort;
      }
      if (side.hostShort) {
        return "Results on " + side.hostShort;
      }
      return rawPathName(path);
    }
    // Anchor text for links to one panel's current directory: the run the
    // directory belongs to, identified by kernel and date.
    function panelLinkName(path) {
      const s = parseSide(path);
      if (s.run && s.hostShort) {
        return sideLead(s, path) + ": " + trimArch(s.run.kernel) + " (" + s.run.date + ")";
      }
      return sideLead(s, path);
    }
    // Anchor text for links to the whole two-panel picker view: workload and
    // host stated once, then only what distinguishes the two runs (kernel
    // when it differs, dates always -- they identify the runs).
    function viewLinkName(basePath, targetPath) {
      const b = parseSide(basePath), t = parseSide(targetPath);
      const wlSuffix = (b.run && t.run && t.run.workload !== b.run.workload) ? " " + t.run.workload : "";
      if (b.run && t.run && b.hostShort && b.hostShort === t.hostShort) {
        const lead = sideLead(b, basePath);
        if (b.run.kernel === t.run.kernel) {
          return lead + ": " + b.run.date + " vs " + t.run.date + wlSuffix + " (kernel " + trimArch(b.run.kernel) + ")";
        }
        return lead + ": " + trimArch(b.run.kernel) + " (" + b.run.date + ") vs " +
               trimArch(t.run.kernel) + " (" + t.run.date + wlSuffix + ")";
      }
      if (b.run && t.run) {
        return trimArch(b.run.kernel) + " on " + b.hostShort + " (" + b.run.date + ") vs " +
               trimArch(t.run.kernel) + " on " + t.hostShort + " (" + t.run.date + ")";
      }
      return sideLead(b, basePath) + " vs " + sideLead(t, targetPath);
    }
    // Wire a 📋/🔗 pair: left click = rich-text link, right click = plain URL.
    function wireCopyPair(copyBtn, shortBtn, urlFn, nameFn) {
      copyBtn.onclick = () => copyLink(urlFn(), nameFn(), copyBtn);
      copyBtn.oncontextmenu = (e) => {
        e.preventDefault();
        copyText(urlFn(), copyBtn);
      };
      shortBtn.onclick = () => shortenAndCopy(urlFn(), nameFn(), shortBtn, true);
      shortBtn.oncontextmenu = (e) => {
        e.preventDefault();
        shortenAndCopy(urlFn(), nameFn(), shortBtn, false);
      };
    }
    wireCopyPair(document.getElementById("copylink-btn"), document.getElementById("shortlink-btn"),
      () => window.location.href, () => viewLinkName(currentBasePath, currentTargetPath));
    wireCopyPair(document.getElementById("base-copy-btn"), document.getElementById("base-shortlink-btn"),
      () => fullUrlFor(currentBasePath), () => panelLinkName(currentBasePath));
    wireCopyPair(document.getElementById("target-copy-btn"), document.getElementById("target-shortlink-btn"),
      () => fullUrlFor(currentTargetPath), () => panelLinkName(currentTargetPath));

    // Without a configured shortener, hide every short-link affordance: the
    // panel and view buttons here, the per-entry buttons (already skipped at
    // creation), and the sort-header spacer that mirrors the per-entry
    // short-link button, so the header columns keep aligning with the now
    // narrower rows.
    if (!shortenerEnabled) {
      for (const id of ["base-shortlink-btn", "target-shortlink-btn", "shortlink-btn"]) {
        const btn = document.getElementById(id);
        if (btn) btn.style.display = "none";
      }
      const spacers = document.querySelectorAll(".list-header .hdr-spacer");
      if (spacers.length > 1) spacers[1].style.display = "none";
    }
