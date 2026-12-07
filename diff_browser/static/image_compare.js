const imgBase = document.getElementById('imgBase');
  const imgTarget = document.getElementById('imgTarget');
  const baseImg = document.getElementById('baseImg');
  const overlayImg = document.getElementById('overlayImg');
  const baseUrlInput = document.getElementById('baseUrl');
  const targetUrlInput = document.getElementById('targetUrl');

  // Horizontal/vertical mode: click an image to toggle between fitting the
  // pane and its actual size (the pane scrolls to pan around when enlarged).
  [imgBase, imgTarget].forEach(img => {
    img.addEventListener('click', () => img.classList.toggle('zoomed'));
  });

  // State injected by the server (see image_compare.html).
  const DIFF_BROWSER = window.DIFF_BROWSER;
  const initialLayout = DIFF_BROWSER.layout;
  const initialOpacity = DIFF_BROWSER.opacity;
  const initialScale = DIFF_BROWSER.scale;
  const initialTx = DIFF_BROWSER.tx;
  const initialTy = DIFF_BROWSER.ty;

  function loadImages() {
    const baseUrl = baseUrlInput.value.trim();
    const targetUrl = targetUrlInput.value.trim();
    imgBase.src = baseUrl;
    imgTarget.src = targetUrl;
    baseImg.src = baseUrl;
    overlayImg.src = targetUrl;
    syncUrl();
  }
  document.getElementById('loadBtn').onclick = loadImages;

  document.getElementById('swapBtn').onclick = () => {
    const tmp = baseUrlInput.value;
    baseUrlInput.value = targetUrlInput.value;
    targetUrlInput.value = tmp;
    scrollInputToEnd(baseUrlInput);
    scrollInputToEnd(targetUrlInput);
    loadImages();
  };

  // Show the tail of a long URL (most distinguishing part) instead of the head
  // whenever the field isn't focused for editing.
  function scrollInputToEnd(input) {
    requestAnimationFrame(() => { input.scrollLeft = input.scrollWidth; });
  }
  [baseUrlInput, targetUrlInput].forEach(input => {
    input.addEventListener('blur', () => scrollInputToEnd(input));
    scrollInputToEnd(input);
  });

  // --- Layout switching ---
  const sideBySide = document.getElementById('sideBySide');
  const overlayView = document.getElementById('overlayView');
  const layoutButtons = document.querySelectorAll('#layoutSwitch button');
  let currentLayout = initialLayout;

  function setLayout(layout) {
    currentLayout = layout;
    layoutButtons.forEach(b => b.classList.toggle('active', b.dataset.layout === layout));
    if (layout === 'overlay') {
      sideBySide.style.display = 'none';
      overlayView.classList.add('active');
      alignOverlayToBase();
    } else {
      sideBySide.style.display = 'flex';
      overlayView.classList.remove('active');
      sideBySide.classList.remove('horizontal', 'vertical');
      sideBySide.classList.add(layout);
    }
    syncUrl();
  }
  layoutButtons.forEach(btn => {
    btn.onclick = () => setLayout(btn.dataset.layout);
  });

  // --- Overlay controls: opacity ---
  const opacitySlider = document.getElementById('opacity');
  const opacityVal = document.getElementById('opacityVal');
  overlayImg.style.opacity = initialOpacity / 100;
  opacitySlider.addEventListener('input', () => {
    overlayImg.style.opacity = opacitySlider.value / 100;
    opacityVal.textContent = opacitySlider.value + '%';
  });
  opacitySlider.addEventListener('change', syncUrl);

  // Position the overlay image so its bottom-left corner matches the base
  // image's own bottom-left corner -- not the stage's corner, since the base
  // image is centered in the stage and may not touch its edges. Re-run
  // whenever the base image's rendered box could have changed.
  function alignOverlayToBase() {
    const stageEl = document.getElementById('overlayStage');
    const stageRect = stageEl.getBoundingClientRect();
    const baseRect = baseImg.getBoundingClientRect();
    if (!stageRect.width || !baseRect.width) return;
    overlayImg.style.left = (baseRect.left - stageRect.left) + 'px';
    overlayImg.style.bottom = (stageRect.bottom - baseRect.bottom) + 'px';
  }
  baseImg.addEventListener('load', alignOverlayToBase);
  window.addEventListener('resize', alignOverlayToBase);

  // --- Overlay controls: scale, drag/pan ---
  let overlayState = { x: initialTx, y: initialTy, scale: initialScale / 100 };
  const scaleSlider = document.getElementById('scale');
  const scaleVal = document.getElementById('scaleVal');

  function applyOverlayTransform() {
    overlayImg.style.transform =
      `translate(${overlayState.x}px, ${overlayState.y}px) scale(${overlayState.scale})`;
  }
  applyOverlayTransform();

  function resetOverlayTransform() {
    overlayState = { x: 0, y: 0, scale: 1 };
    scaleSlider.value = 100;
    scaleVal.textContent = '100%';
    applyOverlayTransform();
    syncUrl();
  }
  document.getElementById('resetOverlay').onclick = resetOverlayTransform;

  scaleSlider.addEventListener('input', () => {
    overlayState.scale = scaleSlider.value / 100;
    scaleVal.textContent = scaleSlider.value + '%';
    applyOverlayTransform();
  });
  scaleSlider.addEventListener('change', syncUrl);

  const stage = document.getElementById('overlayStage');
  let dragging = false;
  let dragStart = { x: 0, y: 0 };
  let overlayStart = { x: 0, y: 0 };

  stage.addEventListener('mousedown', (e) => {
    dragging = true;
    stage.classList.add('grabbing');
    dragStart = { x: e.clientX, y: e.clientY };
    overlayStart = { x: overlayState.x, y: overlayState.y };
  });
  window.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    overlayState.x = overlayStart.x + (e.clientX - dragStart.x);
    overlayState.y = overlayStart.y + (e.clientY - dragStart.y);
    applyOverlayTransform();
  });
  window.addEventListener('mouseup', () => {
    if (!dragging) return;
    dragging = false;
    stage.classList.remove('grabbing');
    syncUrl();
  });

  stage.addEventListener('wheel', (e) => {
    e.preventDefault();
    const delta = e.deltaY < 0 ? 1.08 : 1 / 1.08;
    let newScale = overlayState.scale * delta;
    newScale = Math.max(0.25, Math.min(3, newScale));
    overlayState.scale = newScale;
    scaleSlider.value = Math.round(newScale * 100);
    scaleVal.textContent = scaleSlider.value + '%';
    applyOverlayTransform();
    syncUrl();
  }, { passive: false });

  // --- Keep the URL shareable: reflect current state in query params ---
  function syncUrl() {
    const url = new URL(window.location);
    url.searchParams.set('base', baseUrlInput.value.trim());
    url.searchParams.set('target', targetUrlInput.value.trim());
    url.searchParams.set('layout', currentLayout);
    url.searchParams.set('opacity', opacitySlider.value);
    url.searchParams.set('scale', scaleSlider.value);
    url.searchParams.set('tx', Math.round(overlayState.x));
    url.searchParams.set('ty', Math.round(overlayState.y));
    window.history.replaceState({}, '', url);
  }

  // --- Link copies: rich text on left click, plain URL on right click -------
  // Same scheme as the picker view: left click writes a text/html flavor
  // (<a href="URL">Name</a>) plus the bare URL as text/plain; right click
  // copies only the plain URL. The name is the two compared filenames.
  function escapeHtml(s) {
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  async function writeRichText(url, name) {
    const html = '<a href="' + escapeHtml(url) + '">' + escapeHtml(name) + '</a>';
    await navigator.clipboard.write([new ClipboardItem({
      'text/html': new Blob([html], { type: 'text/html' }),
      'text/plain': new Blob([url], { type: 'text/plain' })
    })]);
  }
  function flashBtn(btn, mark) {
    const original = btn.textContent;
    btn.textContent = mark;
    setTimeout(() => { btn.textContent = original; }, 1500);
  }
  async function copyPlain(url, btn) {
    try {
      await navigator.clipboard.writeText(url);
      flashBtn(btn, '✓ Copied');
    } catch (e) {
      window.prompt('Copy this link:', url);
    }
  }
  async function copyLink(url, name, btn) {
    try {
      await writeRichText(url, name);
      flashBtn(btn, '✓ Copied');
    } catch (e) {
      console.warn('Rich-text copy unavailable, falling back to plain URL:', e);
      await copyPlain(url, btn);
    }
  }
  function imageCompareName() {
    const nameFor = (u) => {
      const p = u.trim().split('?')[0].split('/').pop() || '';
      try { return decodeURIComponent(p); } catch (e) { return p; }
    };
    const b = nameFor(baseUrlInput.value), t = nameFor(targetUrlInput.value);
    if (b && t) return b + ' vs ' + t;
    return 'Image comparison';
  }
  document.getElementById('shareBtn').onclick = () => {
    syncUrl();
    copyLink(window.location.href, imageCompareName(), document.getElementById('shareBtn'));
  };
  document.getElementById('shareBtn').oncontextmenu = (e) => {
    e.preventDefault();
    syncUrl();
    copyPlain(window.location.href, document.getElementById('shareBtn'));
  };

  const urlBasePath = window.location.pathname.replace(/\/image-compare\/?$/, '');
  async function shortenAndCopy(longUrl, name, btn, asRich) {
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Shortening…';
    let url = longUrl;
    try {
      const res = await fetch(`${urlBasePath}/shorten?url=` + encodeURIComponent(longUrl));
      const data = await res.json();
      if (!res.ok || data.error) {
        throw new Error(data.error || ('HTTP ' + res.status));
      }
      url = data.short_url;
    } catch (err) {
      console.error('Shorten failed:', err);
      alert('Could not create a short link (' + err.message + '). Copying the full URL instead.');
    }
    btn.textContent = original;
    if (asRich) {
      await copyLink(url, name, btn);
    } else {
      await copyPlain(url, btn);
    }
    setTimeout(() => { btn.disabled = false; }, 1500);
  }
  document.getElementById('shortlinkBtn').onclick = () => {
    syncUrl();
    shortenAndCopy(window.location.href, imageCompareName(), document.getElementById('shortlinkBtn'), true);
  };
  document.getElementById('shortlinkBtn').oncontextmenu = (e) => {
    e.preventDefault();
    syncUrl();
    shortenAndCopy(window.location.href, imageCompareName(), document.getElementById('shortlinkBtn'), false);
  };

  // Initial render. The URL inputs ship empty in the HTML; fill them
  // (and the control readouts) from the injected state BEFORE the first
  // image load, or loadImages() runs on empty inputs and syncUrl()
  // rewrites the shareable URL to defaults.
  baseUrlInput.value = DIFF_BROWSER.baseUrl;
  targetUrlInput.value = DIFF_BROWSER.targetUrl;
  opacitySlider.value = initialOpacity;
  document.getElementById('opacityVal').textContent = initialOpacity + '%';
  scaleSlider.value = initialScale;
  document.getElementById('scaleVal').textContent = initialScale + '%';
  scrollInputToEnd(baseUrlInput);
  scrollInputToEnd(targetUrlInput);
  setLayout(initialLayout);
  loadImages();


  // Without a configured shortener, hide the short-link button.
  if (!DIFF_BROWSER.shortenerEnabled) {
    const btn = document.getElementById('shortlinkBtn');
    if (btn) btn.style.display = 'none';
  }
