(() => {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const applyTgSafeAreas = () => {
    if (!tg) return;
    const inset = tg.safeAreaInset || {};
    const cInset = tg.contentSafeAreaInset || {};
    const top = Math.max(Number(inset.top || 0), Number(cInset.top || 0));
    const right = Math.max(Number(inset.right || 0), Number(cInset.right || 0));
    const bottom = Math.max(Number(inset.bottom || 0), Number(cInset.bottom || 0));
    const left = Math.max(Number(inset.left || 0), Number(cInset.left || 0));
    const root = document.documentElement.style;
    root.setProperty("--safe-top", `${top}px`);
    root.setProperty("--safe-right", `${right}px`);
    root.setProperty("--safe-bottom", `${bottom}px`);
    root.setProperty("--safe-left", `${left}px`);
  };

  if (tg) {
    try {
      tg.ready();
      tg.expand();
      if (typeof tg.disableVerticalSwipes === "function") tg.disableVerticalSwipes();
      if (typeof tg.requestFullscreen === "function" && !tg.isFullscreen) {
        tg.requestFullscreen();
      }
      if (tg.setHeaderColor) tg.setHeaderColor("#0b0b0f");
      if (tg.setBackgroundColor) tg.setBackgroundColor("#0b0b0f");
      applyTgSafeAreas();
      if (typeof tg.onEvent === "function") {
        tg.onEvent("safeAreaChanged", applyTgSafeAreas);
        tg.onEvent("contentSafeAreaChanged", applyTgSafeAreas);
        tg.onEvent("fullscreenChanged", applyTgSafeAreas);
      }
    } catch (_) {}
  }

  const tgUser = tg && tg.initDataUnsafe && tg.initDataUnsafe.user ? tg.initDataUnsafe.user : null;

  const state = {
    config: { brand: "StreamFlix", embed_base_url: "https://vegaplay.im", movie_genres: [], tv_genres: [] },
    user: tgUser,
    profile: null,
    serverHistory: [],
    fsubVerified: false,
    pendingWatch: null,
    homeData: null,
    heroItem: null,
    currentRoute: "home",
    browseType: "movie",
    browseGenre: null,
    browsePage: 1,
    browseTotalPages: 1,
    searchType: "all",
    searchTimer: null,
    activeModalItem: null,
    activePlayerItem: null,
  };

  const LS_MYLIST = "streamflix_mylist_v1";
  const LS_HISTORY = "streamflix_history_v1";
  const LS_REWARDED_TS = "streamflix_rewarded_last_ts_v1";

  let inAppInitialized = false;
  let pendingAdWatch = null;
  let playerTimerId = null;
  let playerAdRemainingSec = 0;
  let playerAdInFlight = false;
  let playerStreamActive = false;
  let stageMode = "none"; // "none" | "fullscreen" | "rotated"

  function isUserPremium() {
    return Boolean(state.profile && state.profile.is_premium);
  }

  function getMonetagSdkFunc() {
    const fnName = (state.config.monetag && state.config.monetag.sdk_func) || "show_12582571";
    return typeof window[fnName] === "function" ? window[fnName] : null;
  }

  function rewardedWindowMs(mode) {
    if (mode === "6h") return 6 * 3600 * 1000;
    if (mode === "12h") return 12 * 3600 * 1000;
    if (mode === "24h") return 24 * 3600 * 1000;
    return 0; // "every"
  }

  function isRewardedUnlockActive() {
    const m = state.config.monetag;
    if (!m || !m.rewarded_enabled) return false;
    const winMs = rewardedWindowMs(m.rewarded_mode || "every");
    if (winMs <= 0) return false;
    const lastTs = Number(localStorage.getItem(LS_REWARDED_TS) || "0");
    return lastTs > 0 && Date.now() - lastTs <= winMs;
  }

  function shouldShowRewardedAd() {
    if (isUserPremium()) return false;
    const m = state.config.monetag;
    if (!m || !m.enabled || !m.rewarded_enabled) return false;
    const sdk = getMonetagSdkFunc();
    if (!sdk) return false;
    const winMs = rewardedWindowMs(m.rewarded_mode || "every");
    if (winMs <= 0) return true;
    const lastTs = Number(localStorage.getItem(LS_REWARDED_TS) || "0");
    return !lastTs || Date.now() - lastTs > winMs;
  }

  function initInAppInterstitial() {
    // NEVER arm passive In-App interstitial if:
    // - already initialized / user is Premium / Rewarded unlock active
    // - Player-view active timer or Rewarded play gate is enabled (prevents double-ads)
    // - user is currently on the player screen
    if (inAppInitialized || isUserPremium() || isRewardedUnlockActive()) return;
    if (state.currentRoute === "player") return;
    const m = state.config.monetag;
    if (!m || !m.enabled || !m.inapp_enabled) return;
    if (m.rewarded_enabled || m.player_timer_enabled !== false) return;
    const sdk = getMonetagSdkFunc();
    if (!sdk) return;
    try {
      inAppInitialized = true;
      sdk({
        type: "inApp",
        inAppSettings: {
          frequency: Number(m.inapp_frequency || 2),
          capping: Number(m.inapp_capping || 0.5),
          interval: Number(m.inapp_interval || 30),
          timeout: Number(m.inapp_timeout || 5),
          everyPage: false,
        },
      });
    } catch (_) {}
  }

  function formatAdCountdown(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const mm = String(m).padStart(2, "0");
    const ss = String(r).padStart(2, "0");
    return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
  }

  function isPlayerTimerEligible() {
    if (isUserPremium() || !playerStreamActive || state.currentRoute !== "player") return false;
    const m = state.config.monetag;
    if (!m || !m.enabled || m.player_timer_enabled === false) return false;
    return Boolean(getMonetagSdkFunc());
  }

  function updatePlayerAdCountdownUi(customMsg = "") {
    const topPill = $("playerAdCountdownPill");
    const topTxt = $("playerAdCountdownText");
    const fsPill = $("fsAdCountdownPill");
    const fsTxt = $("fsAdCountdownText");
    const eligible = isPlayerTimerEligible();
    if (!eligible) {
      if (topPill) topPill.classList.add("hidden");
      if (fsPill) fsPill.classList.add("hidden");
      return;
    }
    const label = customMsg || (
      document.visibilityState !== "visible"
        ? `Paused • Next ad ${formatAdCountdown(playerAdRemainingSec)}`
        : `Next ad in ${formatAdCountdown(playerAdRemainingSec)}`
    );
    if (topTxt) topTxt.textContent = label;
    if (topPill) topPill.classList.remove("hidden");
    if (fsTxt) fsTxt.textContent = label;
    if (fsPill) {
      const inStage = stageMode !== "none" || Boolean(document.fullscreenElement || document.webkitFullscreenElement);
      fsPill.classList.toggle("hidden", !inStage);
    }
  }

  function stopPlayerAdTimer() {
    if (playerTimerId !== null) {
      clearInterval(playerTimerId);
      playerTimerId = null;
    }
    playerStreamActive = false;
    playerAdInFlight = false;
    playerAdRemainingSec = 0;
    updatePlayerAdCountdownUi();
  }

  function triggerPlayerMidrollAd() {
    const sdk = getMonetagSdkFunc();
    if (!sdk || playerAdInFlight) return;
    playerAdInFlight = true;
    updatePlayerAdCountdownUi("Loading ad...");

    // Ensure native container fullscreen doesn't mask body-level Monetag overlay
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement || document.mozFullScreenElement;
    if (fsEl) {
      const wasPortrait = window.innerHeight > window.innerWidth;
      try {
        if (document.exitFullscreen) document.exitFullscreen().catch(() => {});
        else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
      } catch (_) {}
      if (typeof window.__streamStageMode === "function") {
        window.__streamStageMode(wasPortrait ? "rotated" : "fullscreen", false);
      }
    }

    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      playerAdInFlight = false;
      if (!isPlayerTimerEligible()) {
        stopPlayerAdTimer();
        return;
      }
      const m = state.config.monetag || {};
      playerAdRemainingSec = Math.max(30, Number(m.player_repeat_ad_seconds || 900));
      updatePlayerAdCountdownUi();
    };
    const safety = setTimeout(finish, 15000);
    try {
      Promise.resolve(sdk()).finally(() => {
        clearTimeout(safety);
        finish();
      });
    } catch (_) {
      clearTimeout(safety);
      finish();
    }
  }

  function startPlayerAdTimer() {
    stopPlayerAdTimer();
    playerStreamActive = true;
    if (!isPlayerTimerEligible()) {
      playerStreamActive = false;
      updatePlayerAdCountdownUi();
      return;
    }
    const m = state.config.monetag || {};
    playerAdRemainingSec = Math.max(15, Number(m.player_first_ad_seconds || 300));
    updatePlayerAdCountdownUi();

    playerTimerId = setInterval(() => {
      if (!isPlayerTimerEligible()) {
        if (state.currentRoute !== "player") stopPlayerAdTimer();
        else updatePlayerAdCountdownUi();
        return;
      }
      if (playerAdInFlight || document.visibilityState !== "visible") {
        updatePlayerAdCountdownUi();
        return;
      }
      const adModalOpen = !$("adGateModal").classList.contains("hidden");
      const fsubOpen = !$("fsubModal").classList.contains("hidden");
      if (adModalOpen || fsubOpen) return;

      playerAdRemainingSec = Math.max(0, playerAdRemainingSec - 1);
      if (playerAdRemainingSec <= 0) {
        triggerPlayerMidrollAd();
      } else {
        updatePlayerAdCountdownUi();
      }
    }, 1000);
  }

  function openPremiumCheckout() {
    const bot = (state.config && state.config.bot_username) || "";
    const url = bot ? `https://t.me/${bot}?start=premium` : "https://t.me/IMDB_Stream_Bot?start=premium";
    if (tg && tg.openTelegramLink) {
      try {
        tg.openTelegramLink(url);
        return;
      } catch (_) {}
    }
    window.open(url, "_blank", "noopener");
  }

  const $ = (id) => document.getElementById(id);

  function loadStore(key) {
    try {
      const raw = localStorage.getItem(key);
      return raw ? JSON.parse(raw) : [];
    } catch (_) {
      return [];
    }
  }

  function saveStore(key, arr) {
    try {
      localStorage.setItem(key, JSON.stringify(arr));
    } catch (_) {}
  }

  function isInMyList(mediaType, id) {
    return loadStore(LS_MYLIST).some((x) => x.media_type === mediaType && String(x.id) === String(id));
  }

  function toggleMyList(item) {
    if (!item || !item.id) return false;
    let list = loadStore(LS_MYLIST);
    const idx = list.findIndex((x) => x.media_type === item.media_type && String(x.id) === String(item.id));
    let added = false;
    if (idx >= 0) {
      list.splice(idx, 1);
      toast("Removed from My List");
    } else {
      list.unshift({
        id: item.id,
        media_type: item.media_type || "movie",
        title: item.title,
        year: item.year || "",
        rating: item.rating || 0,
        poster: item.poster || item.poster_lg || "",
      });
      list = list.slice(0, 100);
      added = true;
      toast("Added to My List");
    }
    saveStore(LS_MYLIST, list);
    if (state.currentRoute === "mylist") renderMyList();
    syncListButtons();
    return added;
  }

  function pushHistory(item) {
    if (!item || !item.id) return;
    const entry = {
      id: item.id,
      media_type: item.media_type || "movie",
      title: item.title,
      year: item.year || "",
      rating: item.rating || 0,
      poster: item.poster || item.poster_lg || "",
    };
    let hist = loadStore(LS_HISTORY);
    hist = hist.filter((x) => !(x.media_type === entry.media_type && String(x.id) === String(entry.id)));
    hist.unshift(entry);
    saveStore(LS_HISTORY, hist.slice(0, 25));

    if (state.user && state.user.id) {
      fetch("/api/history", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_id: state.user.id, item: entry }),
      }).catch(() => {});
    }
  }

  async function syncProfile() {
    if (!state.user || !state.user.id) return;
    try {
      const qs = new URLSearchParams({
        user_id: String(state.user.id),
        first_name: state.user.first_name || "",
        username: state.user.username || "",
        photo_url: state.user.photo_url || "",
      });
      const res = await api(`/api/profile?${qs.toString()}`);
      if (res.ok) {
        state.profile = res.profile || null;
        state.serverHistory = Array.isArray(res.history) ? res.history : [];
        if (isUserPremium()) stopPlayerAdTimer();
      }
    } catch (_) {}
  }

  async function checkForceSub(showModalOnFail = true) {
    if (!state.user || !state.user.id) {
      return true;
    }
    try {
      const res = await api(`/api/fsub-check?user_id=${encodeURIComponent(state.user.id)}`);
      if (res.ok) {
        state.fsubVerified = true;
        $("fsubModal").classList.add("hidden");
        return true;
      }
      state.fsubVerified = false;
      if (showModalOnFail) {
        $("fsubBrand").textContent = state.config.brand || "StreamFlix";
        const btns = $("fsubButtons");
        btns.innerHTML = "";
        (res.missing || []).forEach((ch) => {
          if (!ch.url) return;
          const a = document.createElement("a");
          a.href = ch.url;
          a.target = "_blank";
          a.rel = "noopener";
          a.className = "btn btn-secondary";
          a.textContent = `📢 ${ch.label || "Join Updates Channel"}`;
          btns.appendChild(a);
        });
        $("fsubModal").classList.remove("hidden");
      }
      return false;
    } catch (_) {
      return true;
    }
  }

  async function renderProfile() {
    if (state.user && state.user.id) {
      await syncProfile();
    }
    const p = state.profile || state.user;
    const avatarEl = $("profileAvatar");
    if (p && p.photo_url) {
      avatarEl.innerHTML = `<img src="${escapeHtml(p.photo_url)}" alt="" />`;
    } else {
      const initial = (p && p.first_name ? p.first_name[0] : "U").toUpperCase();
      avatarEl.textContent = initial;
    }

    if (state.user && state.user.id) {
      $("profileName").textContent = (p && p.first_name) || "Telegram User";
      $("profileHandle").textContent = p && p.username ? `@${p.username}` : "Telegram Account Connected";
      $("profileIdBadge").textContent = `ID: ${state.user.id}`;
      $("profileIdBadge").classList.remove("hidden");
    } else {
      $("profileName").textContent = "Guest Viewer";
      $("profileHandle").textContent = "Open inside Telegram to sync profile & history";
      $("profileIdBadge").classList.add("hidden");
    }

    const isPremium = Boolean(state.profile && state.profile.is_premium);
    $("profilePlanBadge").textContent = isPremium ? "PREMIUM" : "FREE";
    $("profilePlanBadge").classList.toggle("premium", isPremium);
    $("statPlan").textContent = isPremium ? "Premium" : "Free";
    const upgBtn = $("profileUpgradeBtn");
    if (upgBtn) {
      const premCfg = state.config.premium || { enabled: true, price_inr: 99, price_stars: 69, price_usd_str: "2" };
      const usdPart = premCfg.paypal_enabled ? ` / $${premCfg.price_usd_str || premCfg.price_usd || 2}` : "";
      upgBtn.textContent = `👑 Go Premium (${premCfg.price_stars}★ / ₹${premCfg.price_inr}${usdPart})`;
      upgBtn.classList.toggle("hidden", isPremium || premCfg.enabled === false);
    }

    const history = state.serverHistory.length ? state.serverHistory : loadStore(LS_HISTORY);
    const myList = loadStore(LS_MYLIST);
    $("statWatched").textContent = String(history.length);
    $("statMyList").textContent = String(myList.length);

    const grid = $("historyGrid");
    grid.innerHTML = "";
    if (!history.length) {
      $("historyEmpty").classList.remove("hidden");
      $("clearHistoryBtn").classList.add("hidden");
    } else {
      $("historyEmpty").classList.add("hidden");
      $("clearHistoryBtn").classList.remove("hidden");
      history.forEach((it) => grid.appendChild(createCard(it)));
    }
  }

  function toast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.remove("show"), 2200);
  }

  async function api(path) {
    const res = await fetch(path);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function buildMetaHtml(item) {
    const parts = [];
    if (item.rating) parts.push(`<span class="meta-rating">★ ${item.rating}</span>`);
    if (item.year) parts.push(`<span class="meta-pill">${escapeHtml(item.year)}</span>`);
    if (item.duration) parts.push(`<span class="meta-pill">${escapeHtml(item.duration)}</span>`);
    if (item.media_type === "tv") parts.push(`<span class="meta-pill">Series</span>`);
    else parts.push(`<span class="meta-pill">Movie</span>`);
    (item.genres || []).slice(0, 3).forEach((g) => {
      const name = typeof g === "string" ? g : g.name;
      if (name) parts.push(`<span class="meta-pill">${escapeHtml(name)}</span>`);
    });
    return parts.join("");
  }

  function createCard(item) {
    const el = document.createElement("div");
    el.className = "card";
    const poster = item.poster || item.poster_lg || "";
    const ratingBadge = item.rating ? `<span class="card-badge">★ ${item.rating}</span>` : "";
    const typeBadge = item.media_type === "tv" ? `<span class="card-type">TV</span>` : "";
    el.innerHTML = `
      ${poster ? `<img src="${escapeHtml(poster)}" alt="${escapeHtml(item.title)}" loading="lazy" />` : ""}
      ${ratingBadge}
      ${typeBadge}
      <div class="card-overlay">
        <div class="card-title">${escapeHtml(item.title)}</div>
        <div class="card-sub">${escapeHtml(item.year || (item.media_type === "tv" ? "Series" : "Movie"))}</div>
      </div>
    `;
    el.addEventListener("click", () => openDetailModal(item.media_type, item.id));
    return el;
  }

  function createCarouselRow(title, items) {
    const row = document.createElement("div");
    row.className = "row";
    row.innerHTML = `
      <div class="row-header"><h3 class="row-title">${escapeHtml(title)}</h3></div>
      <div class="row-wrap">
        <button class="row-arrow left" aria-label="Scroll left">‹</button>
        <div class="row-track"></div>
        <button class="row-arrow right" aria-label="Scroll right">›</button>
      </div>
    `;
    const track = row.querySelector(".row-track");
    items.forEach((it) => track.appendChild(createCard(it)));
    row.querySelector(".row-arrow.left").addEventListener("click", () => {
      track.scrollBy({ left: -track.clientWidth * 0.8, behavior: "smooth" });
    });
    row.querySelector(".row-arrow.right").addEventListener("click", () => {
      track.scrollBy({ left: track.clientWidth * 0.8, behavior: "smooth" });
    });
    return row;
  }

  function syncListButtons() {
    if (state.heroItem) {
      const inList = isInMyList(state.heroItem.media_type, state.heroItem.id);
      $("heroListBtn").textContent = inList ? "✓" : "+";
      $("heroListBtn").classList.toggle("in-list", inList);
    }
    if (state.activeModalItem) {
      const inList = isInMyList(state.activeModalItem.media_type, state.activeModalItem.id);
      $("modalListBtn").textContent = inList ? "✓" : "+";
      $("modalListBtn").classList.toggle("in-list", inList);
    }
    if (state.activePlayerItem) {
      const inList = isInMyList(state.activePlayerItem.media_type, state.activePlayerItem.id);
      $("playerListBtn").textContent = inList ? "✓ In My List" : "+ My List";
    }
  }

  function setActiveView(routeName) {
    state.currentRoute = routeName;
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    const map = {
      home: "viewHome",
      movies: "viewBrowse",
      series: "viewBrowse",
      search: "viewSearch",
      mylist: "viewMyList",
      profile: "viewProfile",
      player: "viewPlayer",
    };
    const target = $(map[routeName] || "viewHome");
    if (target) target.classList.add("active");

    document.querySelectorAll("[data-route]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.route === routeName);
    });

    if (tg && tg.BackButton) {
      if (routeName === "player") {
        tg.BackButton.show();
      } else {
        tg.BackButton.hide();
      }
    }
    window.scrollTo({ top: 0, behavior: "instant" });
  }

  function navigate(path, replace = false) {
    if (replace) {
      history.replaceState({}, "", path);
    } else {
      history.pushState({}, "", path);
    }
    handleRoute(path);
  }

  async function loadHome() {
    try {
      const data = state.homeData || (await api("/api/home"));
      state.homeData = data;
      const hero = data.hero;
      state.heroItem = hero;
      const heroEl = $("hero");
      heroEl.classList.remove("skeleton-bg");

      if (hero) {
        const bg = hero.backdrop_orig || hero.backdrop || hero.poster_lg || "";
        $("heroBackdrop").style.backgroundImage = bg ? `url('${bg}')` : "none";
        $("heroBadge").textContent = hero.media_type === "tv" ? "FEATURED SERIES" : "FEATURED MOVIE";
        $("heroTitle").textContent = hero.title;
        $("heroMeta").innerHTML = buildMetaHtml(hero);
        $("heroOverview").textContent = hero.overview || "";
        syncListButtons();
      }

      const container = $("rowsContainer");
      container.innerHTML = "";

      const hist = loadStore(LS_HISTORY);
      if (hist.length > 0) {
        container.appendChild(createCarouselRow("Continue Watching", hist));
      }

      (data.rows || []).forEach((r) => {
        if (r.items && r.items.length) {
          container.appendChild(createCarouselRow(r.title, r.items));
        }
      });
    } catch (err) {
      $("heroTitle").textContent = "Unable to load catalog";
      $("heroOverview").textContent = "Please check your internet connection and reload.";
    }
  }

  async function openBrowse(mediaType) {
    state.browseType = mediaType;
    state.browsePage = 1;
    $("browseTitle").textContent = mediaType === "tv" ? "TV Series & Web Shows" : "Movies";
    const genres = mediaType === "tv" ? state.config.tv_genres : state.config.movie_genres;
    const chipsEl = $("genreChips");
    chipsEl.innerHTML = "";

    const defaultGenre = genres[0] ? genres[0].id : 28;
    if (!state.browseGenre || !genres.some((g) => String(g.id) === String(state.browseGenre))) {
      state.browseGenre = defaultGenre;
    }

    genres.forEach((g) => {
      const btn = document.createElement("button");
      btn.className = `chip ${String(g.id) === String(state.browseGenre) ? "active" : ""}`;
      btn.textContent = g.name;
      btn.addEventListener("click", () => {
        state.browseGenre = g.id;
        state.browsePage = 1;
        chipsEl.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
        btn.classList.add("active");
        fetchBrowseGrid(false);
      });
      chipsEl.appendChild(btn);
    });

    await fetchBrowseGrid(false);
  }

  async function fetchBrowseGrid(append = false) {
    const grid = $("browseGrid");
    if (!append) grid.innerHTML = "";
    try {
      const data = await api(`/api/genre/${state.browseType}/${state.browseGenre}?page=${state.browsePage}`);
      state.browseTotalPages = data.total_pages || 1;
      (data.results || []).forEach((it) => grid.appendChild(createCard(it)));
      $("loadMoreBtn").classList.toggle("hidden", state.browsePage >= state.browseTotalPages);
    } catch (_) {
      toast("Failed to load titles");
    }
  }

  function renderMyList() {
    const list = loadStore(LS_MYLIST);
    const grid = $("myListGrid");
    grid.innerHTML = "";
    if (!list.length) {
      $("myListEmpty").classList.remove("hidden");
      return;
    }
    $("myListEmpty").classList.add("hidden");
    list.forEach((it) => grid.appendChild(createCard(it)));
  }

  async function performSearch(query) {
    const grid = $("searchGrid");
    const status = $("searchStatus");
    const clean = query.trim();
    if (!clean) {
      grid.innerHTML = "";
      status.textContent = "Type a movie or web series name to search.";
      return;
    }
    status.textContent = `Searching for "${clean}"...`;
    try {
      const data = await api(`/api/search?q=${encodeURIComponent(clean)}&type=${state.searchType}`);
      const results = data.results || [];
      grid.innerHTML = "";
      if (!results.length) {
        status.textContent = `No results found for "${clean}".`;
        return;
      }
      status.textContent = `Found ${data.total_results || results.length} results for "${clean}"`;
      results.forEach((it) => grid.appendChild(createCard(it)));
    } catch (_) {
      status.textContent = "Search failed. Please try again.";
    }
  }

  async function openDetailModal(mediaType, id) {
    const modal = $("detailModal");
    modal.classList.remove("hidden");
    $("modalTitle").textContent = "Loading...";
    $("modalOverview").textContent = "";
    $("modalMeta").innerHTML = "";
    $("modalCast").innerHTML = "";
    $("modalTagline").textContent = "";
    $("modalSimilarWrap").classList.add("hidden");
    $("modalHeroImg").src = "";

    try {
      const d = await api(`/api/details/${mediaType}/${id}`);
      state.activeModalItem = d;
      $("modalHeroImg").src = d.backdrop || d.poster_lg || d.poster || "";
      $("modalTitle").textContent = d.title;
      $("modalMeta").innerHTML = buildMetaHtml(d);
      $("modalTagline").textContent = d.tagline || "";
      $("modalOverview").textContent = d.overview || "No description available.";
      $("modalTrailerBtn").classList.toggle("hidden", !d.trailer_key);

      const castEl = $("modalCast");
      castEl.innerHTML = "";
      (d.cast || []).slice(0, 8).forEach((c) => {
        const chip = document.createElement("div");
        chip.className = "cast-chip";
        chip.innerHTML = `${c.photo ? `<img src="${escapeHtml(c.photo)}" alt="" />` : ""}<span>${escapeHtml(c.name)}</span>`;
        castEl.appendChild(chip);
      });

      const sim = d.similar || [];
      if (sim.length) {
        $("modalSimilarWrap").classList.remove("hidden");
        const sg = $("modalSimilarGrid");
        sg.innerHTML = "";
        sim.slice(0, 12).forEach((s) => sg.appendChild(createCard(s)));
      }
      syncListButtons();
    } catch (_) {
      $("modalTitle").textContent = "Failed to load details";
    }
  }

  function closeDetailModal() {
    $("detailModal").classList.add("hidden");
  }

  function openTrailer(key) {
    if (!key) return toast("Trailer unavailable");
    $("trailerFrameWrap").innerHTML = `
      <iframe
        src="https://www.youtube.com/embed/${encodeURIComponent(key)}?autoplay=1&rel=0"
        allow="autoplay; encrypted-media; fullscreen; picture-in-picture"
        allowfullscreen
      ></iframe>
    `;
    $("trailerModal").classList.remove("hidden");
  }

  function closeTrailer() {
    $("trailerModal").classList.add("hidden");
    $("trailerFrameWrap").innerHTML = "";
  }

  function renderVegaplayEmbed(imdbId) {
    const base = (state.config.embed_base_url || "https://vegaplay.im").replace(/\/+$/, "");
    const src = `${base}/${encodeURIComponent(imdbId)}`;
    return `<iframe src="${src}" width="100%" height="100%" style="position:absolute;top:0;left:0;width:100%;height:100%;border:0" allowfullscreen="true" webkitallowfullscreen="true" mozallowfullscreen="true" allow="autoplay; encrypted-media; fullscreen *; picture-in-picture; clipboard-write" referrerpolicy="origin-when-cross-origin" loading="lazy"></iframe>`;
  }

  async function openPlayer(mediaType, id, skipAdGate = false) {
    closeDetailModal();
    if (state.user && state.user.id && !state.fsubVerified) {
      const ok = await checkForceSub(true);
      if (!ok) {
        state.pendingWatch = { mediaType, id };
        return;
      }
    }

    // Monetag Rewarded Interstitial Gate (NO Popup; skipped automatically for Premium users)
    if (!skipAdGate && shouldShowRewardedAd()) {
      const m = state.config.monetag || {};
      const mode = m.rewarded_mode || "every";
      const premCfg = state.config.premium || { price_inr: 99, price_stars: 69, price_usd_str: "2" };
      const usdPart = premCfg.paypal_enabled ? ` / $${premCfg.price_usd_str || premCfg.price_usd || 2}` : "";
      $("adGateTitle").textContent = mode === "every" ? "Watch Short Ad to Play" : `Unlock ${mode.toUpperCase()} Ad-Free`;
      $("adGateMsg").textContent =
        mode === "every"
          ? "Watch 1 short ad to start streaming this title — or upgrade to Premium for zero ads!"
          : `Watch 1 short ad to unlock ${mode} of ad-free streaming — or upgrade to Premium for 1/3/6 months!`;
      $("adUpgradeBtn").textContent = `👑 Go Ad-Free (${premCfg.price_stars}★ / ₹${premCfg.price_inr}${usdPart})`;
      pendingAdWatch = { mediaType, id };
      $("adGateModal").classList.remove("hidden");
      return;
    }

    stopPlayerAdTimer();
    setActiveView("player");
    $("playerTitle").textContent = "Loading...";
    $("playerMeta").innerHTML = "";
    $("playerOverview").textContent = "";
    $("playerCast").innerHTML = "";
    $("playerImdbPill").classList.add("hidden");
    $("seasonsSection").classList.add("hidden");
    $("playerSimilarSection").classList.add("hidden");
    $("playerFrameContainer").classList.remove("hidden");
    $("playerFrameContainer").innerHTML = "";
    $("playerError").classList.add("hidden");

    try {
      const d = await api(`/api/details/${mediaType}/${id}`);
      state.activePlayerItem = d;
      document.title = `${d.title} — ${state.config.brand}`;
      pushHistory(d);

      $("playerTitle").textContent = d.title;
      $("playerMeta").innerHTML = buildMetaHtml(d);
      $("playerOverview").textContent = d.overview || "";
      $("playerTrailerBtn").classList.toggle("hidden", !d.trailer_key);
      $("playerErrTrailerBtn").classList.toggle("hidden", !d.trailer_key);

      if (d.imdb_id) {
        $("playerImdbPill").textContent = `IMDb ${d.imdb_id}`;
        $("playerImdbPill").classList.remove("hidden");
        // Verify stream exists on embed server before showing dead iframe
        let available = true;
        try {
          const st = await api(`/api/embed-status/${encodeURIComponent(d.imdb_id)}`);
          if (st && st.available === false) available = false;
        } catch (_) {}
        if (available) {
          $("playerFrameContainer").innerHTML = renderVegaplayEmbed(d.imdb_id);
          startPlayerAdTimer();
        } else {
          stopPlayerAdTimer();
          $("playerFrameContainer").classList.add("hidden");
          $("playerError").classList.remove("hidden");
          $("playerErrorMsg").textContent = "This movie/series is not available on the stream server yet. You can watch the trailer below!";
        }
      } else {
        stopPlayerAdTimer();
        $("playerFrameContainer").classList.add("hidden");
        $("playerError").classList.remove("hidden");
      }

      const castEl = $("playerCast");
      castEl.innerHTML = "";
      (d.cast || []).slice(0, 10).forEach((c) => {
        const chip = document.createElement("div");
        chip.className = "cast-chip";
        chip.innerHTML = `${c.photo ? `<img src="${escapeHtml(c.photo)}" alt="" />` : ""}<span>${escapeHtml(c.name)}</span>`;
        castEl.appendChild(chip);
      });

      if (d.media_type === "tv" && d.seasons && d.seasons.length) {
        $("seasonsSection").classList.remove("hidden");
        const sel = $("seasonSelect");
        sel.innerHTML = "";
        d.seasons.forEach((s) => {
          const opt = document.createElement("option");
          opt.value = s.season_number;
          opt.textContent = `${s.name} (${s.episode_count} eps)`;
          sel.appendChild(opt);
        });
        sel.onchange = () => loadEpisodes(d.id, sel.value);
        loadEpisodes(d.id, d.seasons[0].season_number);
      }

      const sim = d.similar || [];
      if (sim.length) {
        $("playerSimilarSection").classList.remove("hidden");
        const sg = $("playerSimilarGrid");
        sg.innerHTML = "";
        sim.slice(0, 12).forEach((s) => sg.appendChild(createCard(s)));
      }
      syncListButtons();
    } catch (_) {
      $("playerTitle").textContent = "Title not found";
      $("playerFrameContainer").classList.add("hidden");
      $("playerError").classList.remove("hidden");
      $("playerErrorMsg").textContent = "Could not load this title from TMDB.";
    }
  }

  async function loadEpisodes(tmdbId, seasonNum) {
    const list = $("episodesList");
    list.innerHTML = "";
    try {
      const data = await api(`/api/tv/${tmdbId}/season/${seasonNum}`);
      (data.episodes || []).forEach((ep) => {
        const card = document.createElement("div");
        card.className = "episode-card";
        card.innerHTML = `
          ${ep.still ? `<img src="${escapeHtml(ep.still)}" alt="" loading="lazy" />` : `<div style="width:112px;height:64px;background:#1d1d2a;border-radius:6px;flex-shrink:0"></div>`}
          <div class="episode-info">
            <h4>E${ep.episode_number}. ${escapeHtml(ep.name)}</h4>
            <p>${escapeHtml(ep.overview || "No synopsis available.")}</p>
          </div>
        `;
        list.appendChild(card);
      });
    } catch (_) {}
  }

  function handleRoute(pathname) {
    const clean = (pathname || "/").split("?")[0];
    const watchMatch = clean.match(/^\/watch\/(movie|tv)\/(\d+)$/i);
    if (watchMatch) {
      openPlayer(watchMatch[1].toLowerCase(), watchMatch[2]);
      return;
    }
    // Clear iframe and player ad timer when leaving player
    stopPlayerAdTimer();
    if (typeof window.__streamStageMode === "function") {
      window.__streamStageMode("none");
    }
    $("playerFrameContainer").innerHTML = "";
    document.title = `${state.config.brand} — Watch Movies & Series`;

    if (clean === "/movies") {
      setActiveView("movies");
      openBrowse("movie");
    } else if (clean === "/series") {
      setActiveView("series");
      openBrowse("tv");
    } else if (clean === "/search") {
      setActiveView("search");
      setTimeout(() => $("searchInput").focus(), 100);
    } else if (clean === "/mylist") {
      setActiveView("mylist");
      renderMyList();
    } else if (clean === "/profile") {
      setActiveView("profile");
      renderProfile();
    } else {
      setActiveView("home");
      loadHome();
    }
  }

  function bindEvents() {
    window.addEventListener("scroll", () => {
      $("navbar").classList.toggle("scrolled", window.scrollY > 36);
    });

    window.addEventListener("popstate", () => handleRoute(location.pathname));

    if (tg && tg.BackButton) {
      tg.BackButton.onClick(() => {
        const fsEl = document.fullscreenElement || document.webkitFullscreenElement || document.mozFullScreenElement;
        if (fsEl || stageMode !== "none") {
          if (typeof window.__exitAllFullscreen === "function") window.__exitAllFullscreen();
          return;
        }
        navigate("/");
      });
    }

    $("brandLogo").addEventListener("click", (e) => {
      e.preventDefault();
      navigate("/");
    });

    document.querySelectorAll("[data-route]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const r = btn.dataset.route;
        navigate(r === "home" ? "/" : `/${r}`);
      });
    });

    $("openSearchBtn").addEventListener("click", () => navigate("/search"));
    $("emptyExploreBtn").addEventListener("click", () => navigate("/"));

    $("heroPlayBtn").addEventListener("click", () => {
      if (state.heroItem) navigate(`/watch/${state.heroItem.media_type}/${state.heroItem.id}`);
    });
    $("heroInfoBtn").addEventListener("click", () => {
      if (state.heroItem) openDetailModal(state.heroItem.media_type, state.heroItem.id);
    });
    $("heroListBtn").addEventListener("click", () => toggleMyList(state.heroItem));

    $("loadMoreBtn").addEventListener("click", () => {
      state.browsePage += 1;
      fetchBrowseGrid(true);
    });

    // Search
    const searchInput = $("searchInput");
    searchInput.addEventListener("input", () => {
      const val = searchInput.value;
      $("clearSearchBtn").classList.toggle("hidden", !val);
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => performSearch(val), 320);
    });
    $("clearSearchBtn").addEventListener("click", () => {
      searchInput.value = "";
      $("clearSearchBtn").classList.add("hidden");
      performSearch("");
      searchInput.focus();
    });
    $("searchFilterTabs").querySelectorAll(".chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.searchType = chip.dataset.type;
        $("searchFilterTabs").querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        if (searchInput.value.trim()) performSearch(searchInput.value);
      });
    });

    // Modals
    $("modalBackdrop").addEventListener("click", closeDetailModal);
    $("modalCloseBtn").addEventListener("click", closeDetailModal);
    $("modalPlayBtn").addEventListener("click", () => {
      if (state.activeModalItem) navigate(`/watch/${state.activeModalItem.media_type}/${state.activeModalItem.id}`);
    });
    $("modalTrailerBtn").addEventListener("click", () => {
      if (state.activeModalItem) openTrailer(state.activeModalItem.trailer_key);
    });
    $("modalListBtn").addEventListener("click", () => toggleMyList(state.activeModalItem));

    $("trailerBackdrop").addEventListener("click", closeTrailer);
    $("trailerCloseBtn").addEventListener("click", closeTrailer);

    // Player controls (Auto Landscape Rotate on Mobile + Fullscreen)
    $("playerBackBtn").addEventListener("click", () => {
      stopPlayerAdTimer();
      setStageMode("none");
      if (history.length > 1) history.back();
      else navigate("/");
    });

    const isMobileDevice = () =>
      window.matchMedia("(pointer: coarse)").matches ||
      /Android|iPhone|iPad|iPod|Mobi/i.test(navigator.userAgent);

    const setStageMode = (mode = "none", controlTgFs = true) => {
      const container = $("playerFrameContainer");
      const exitBtn = $("exitPseudoFsBtn");
      const fsBtn = $("playerFullscreenBtn");
      const rotBtn = $("playerRotateBtn");
      stageMode = mode;
      if (!container) return;

      const active = mode !== "none";
      container.classList.toggle("pseudo-fullscreen", mode === "fullscreen");
      container.classList.toggle("pseudo-rotated", mode === "rotated");
      document.body.classList.toggle("fs-locked", active);
      if (exitBtn) {
        exitBtn.classList.toggle("hidden", !active);
        exitBtn.textContent = mode === "rotated" ? "✕ Exit Landscape" : "✕ Exit Fullscreen";
      }
      if (fsBtn) fsBtn.textContent = active ? "🡼 Exit Fullscreen" : "⛶ Fullscreen";
      if (rotBtn) {
        rotBtn.classList.toggle("active-pill", mode === "rotated");
        rotBtn.textContent = mode === "rotated" ? "⟳ Portrait" : "⟳ Rotate";
      }
      if (!active && screen.orientation && typeof screen.orientation.unlock === "function") {
        try { screen.orientation.unlock(); } catch (_) {}
      }
      updatePlayerAdCountdownUi();
    };
    window.__streamStageMode = setStageMode;

    const exitAllFullscreen = async () => {
      const fsEl = document.fullscreenElement || document.webkitFullscreenElement || document.mozFullScreenElement;
      if (fsEl) {
        try {
          if (document.exitFullscreen) await document.exitFullscreen();
          else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
          else if (document.mozCancelFullScreen) document.mozCancelFullScreen();
        } catch (_) {}
      }
      setStageMode("none");
    };
    window.__exitAllFullscreen = exitAllFullscreen;

    const enterMobileLandscape = async () => {
      const container = $("playerFrameContainer");
      if (!container) return;
      const reqFs = container.requestFullscreen || container.webkitRequestFullscreen || container.mozRequestFullScreen;
      let lockedHardware = false;
      if (typeof reqFs === "function" && screen.orientation && typeof screen.orientation.lock === "function") {
        try {
          await reqFs.call(container);
          await screen.orientation.lock("landscape");
          lockedHardware = window.innerWidth > window.innerHeight;
        } catch (_) {
          lockedHardware = false;
        }
      }
      if (lockedHardware) {
        stageMode = "fullscreen";
        $("playerFullscreenBtn").textContent = "🡼 Exit Fullscreen";
        $("playerRotateBtn").classList.add("active-pill");
        updatePlayerAdCountdownUi();
        return;
      }
      // Fallback: CSS 90deg rotate works inside Telegram WebView & when phone Auto-Rotate is OFF!
      const fsEl = document.fullscreenElement || document.webkitFullscreenElement || document.mozFullScreenElement;
      if (fsEl) {
        try {
          if (document.exitFullscreen) await document.exitFullscreen();
          else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
        } catch (_) {}
      }
      setStageMode("rotated");
    };

    const toggleFullscreen = async () => {
      const container = $("playerFrameContainer");
      if (!container) return;
      const fsEl = document.fullscreenElement || document.webkitFullscreenElement || document.mozFullScreenElement;
      if (fsEl || stageMode !== "none") {
        await exitAllFullscreen();
        return;
      }
      // On portrait mobile phones, Fullscreen automatically rotates into Landscape!
      if (isMobileDevice() && window.innerHeight > window.innerWidth) {
        await enterMobileLandscape();
        return;
      }
      const reqFs = container.requestFullscreen || container.webkitRequestFullscreen || container.mozRequestFullScreen;
      if (reqFs) {
        try {
          await reqFs.call(container);
          $("playerFullscreenBtn").textContent = "🡼 Exit Fullscreen";
          updatePlayerAdCountdownUi();
          return;
        } catch (_) {}
      }
      setStageMode("fullscreen");
    };

    const toggleRotate = async () => {
      const fsEl = document.fullscreenElement || document.webkitFullscreenElement || document.mozFullScreenElement;
      if (stageMode === "rotated" || (fsEl && isMobileDevice())) {
        await exitAllFullscreen();
        return;
      }
      if (window.innerHeight > window.innerWidth) {
        await enterMobileLandscape();
      } else {
        await toggleFullscreen();
      }
    };

    $("playerFullscreenBtn").addEventListener("click", toggleFullscreen);
    $("playerRotateBtn").addEventListener("click", toggleRotate);
    $("exitPseudoFsBtn").addEventListener("click", exitAllFullscreen);

    window.addEventListener("resize", () => {
      if (stageMode === "rotated" && window.innerWidth > window.innerHeight) {
        setStageMode("fullscreen", false);
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (state.currentRoute === "player") {
        updatePlayerAdCountdownUi();
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && stageMode !== "none") {
        setStageMode("none");
      }
    });

    document.addEventListener("fullscreenchange", () => {
      const isFs = Boolean(document.fullscreenElement || document.webkitFullscreenElement);
      const btn = $("playerFullscreenBtn");
      if (btn) btn.textContent = (isFs || stageMode !== "none") ? "🡼 Exit Fullscreen" : "⛶ Fullscreen";
      if (!isFs && stageMode === "fullscreen") {
        stageMode = "none";
      }
      updatePlayerAdCountdownUi();
    });

    $("playerTrailerBtn").addEventListener("click", () => {
      if (state.activePlayerItem) openTrailer(state.activePlayerItem.trailer_key);
    });
    $("playerErrTrailerBtn").addEventListener("click", () => {
      if (state.activePlayerItem) openTrailer(state.activePlayerItem.trailer_key);
    });
    $("playerListBtn").addEventListener("click", () => toggleMyList(state.activePlayerItem));
    const shareTgMovieBtn = $("playerShareTgBtn");
    if (shareTgMovieBtn) {
      shareTgMovieBtn.addEventListener("click", () => {
        const item = state.activePlayerItem;
        const bot = (state.config && state.config.bot_username) || "";
        const brand = (state.config && state.config.brand) || "StreamFlix";
        const title = item ? `${item.title}${item.year ? ` (${item.year})` : ""}` : brand;
        const link =
          item && bot
            ? `https://t.me/${bot}?start=watch_${item.media_type}_${item.id}`
            : location.href;
        const text = `🎬 Watch ${title} on ${brand}! 🍿`;
        const tgShare = `https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(text)}`;
        if (tg && tg.openTelegramLink) {
          try { tg.openTelegramLink(tgShare); return; } catch (_) {}
        }
        window.open(tgShare, "_blank", "noopener");
      });
    }
    $("playerShareBtn").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(location.href);
        toast("Stream link copied!");
      } catch (_) {
        toast("Copy URL from address bar");
      }
    });

    // Home Quick Filter Chips (All / Hindi / South / English / Web Series)
    const homeFilterChips = $("homeFilterChips");
    const homeFilterWrap = $("homeFilterWrap");
    const homeFilterGrid = $("homeFilterGrid");
    const homeFilterMoreBtn = $("homeFilterMoreBtn");
    const rowsContainer = $("rowsContainer");
    let activeHomeFilter = "all";
    let homeFilterPage = 1;

    const loadHomeFilter = async (key, append = false) => {
      if (!homeFilterGrid || !homeFilterMoreBtn) return;
      if (!append) homeFilterGrid.innerHTML = "";
      try {
        const data = await api(`/api/home-filter/${encodeURIComponent(key)}?page=${homeFilterPage}`);
        (data.results || []).forEach((it) => homeFilterGrid.appendChild(createCard(it)));
        homeFilterMoreBtn.classList.toggle("hidden", homeFilterPage >= (data.total_pages || 1));
      } catch (_) {
        toast("Failed to load filtered titles");
      }
    };

    if (homeFilterChips && homeFilterWrap && rowsContainer) {
      homeFilterChips.querySelectorAll(".chip").forEach((chip) => {
        chip.addEventListener("click", () => {
          const key = chip.dataset.filter || "all";
          activeHomeFilter = key;
          homeFilterPage = 1;
          homeFilterChips.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
          chip.classList.add("active");
          if (key === "all") {
            homeFilterWrap.classList.add("hidden");
            rowsContainer.classList.remove("hidden");
          } else {
            rowsContainer.classList.add("hidden");
            homeFilterWrap.classList.remove("hidden");
            loadHomeFilter(key, false);
          }
        });
      });
    }
    if (homeFilterMoreBtn) {
      homeFilterMoreBtn.addEventListener("click", () => {
        if (activeHomeFilter === "all") return;
        homeFilterPage += 1;
        loadHomeFilter(activeHomeFilter, true);
      });
    }

    $("fsubVerifyBtn").addEventListener("click", async () => {
      const btn = $("fsubVerifyBtn");
      btn.textContent = "Checking...";
      const ok = await checkForceSub(true);
      btn.textContent = "🔄 I've Joined — Verify";
      if (ok) {
        toast("Verified! Enjoy streaming 🍿");
        if (state.pendingWatch) {
          const pw = state.pendingWatch;
          state.pendingWatch = null;
          openPlayer(pw.mediaType, pw.id);
        }
      } else {
        toast("Please join the channel first!");
      }
    });

    $("clearHistoryBtn").addEventListener("click", async () => {
      saveStore(LS_HISTORY, []);
      state.serverHistory = [];
      if (state.user && state.user.id) {
        try {
          await fetch(`/api/history?user_id=${encodeURIComponent(state.user.id)}`, { method: "DELETE" });
        } catch (_) {}
      }
      toast("Watch history cleared");
      renderProfile();
    });

    $("profileUpgradeBtn").addEventListener("click", openPremiumCheckout);

    const getAppShareData = () => {
      const brand = (state.config && state.config.brand) || "StreamFlix";
      const bot = (state.config && state.config.bot_username) || "";
      const url = bot ? `https://t.me/${bot}` : location.origin;
      const text = `🍿 Watch Movies & Web Series free on ${brand}! Just search & stream instantly.`;
      return { brand, url, text };
    };

    const copyShareLink = async (url) => {
      try {
        await navigator.clipboard.writeText(url);
        toast("App link copied!");
      } catch (_) {
        toast(url);
      }
    };

    const shareTgBtn = $("shareAppTgBtn");
    if (shareTgBtn) {
      shareTgBtn.addEventListener("click", () => {
        const { url, text } = getAppShareData();
        const tgShare = `https://t.me/share/url?url=${encodeURIComponent(url)}&text=${encodeURIComponent(text)}`;
        if (tg && tg.openTelegramLink) {
          try { tg.openTelegramLink(tgShare); return; } catch (_) {}
        }
        window.open(tgShare, "_blank", "noopener");
      });
    }

    const shareOtherBtn = $("shareAppOtherBtn");
    if (shareOtherBtn) {
      shareOtherBtn.addEventListener("click", async () => {
        const { brand, url, text } = getAppShareData();
        if (navigator.share) {
          try {
            await navigator.share({ title: brand, text, url });
            return;
          } catch (err) {
            if (err && err.name === "AbortError") return;
          }
        }
        await copyShareLink(url);
      });
    }

    const shareCopyBtn = $("shareAppCopyBtn");
    if (shareCopyBtn) {
      shareCopyBtn.addEventListener("click", () => {
        copyShareLink(getAppShareData().url);
      });
    }
    $("adUpgradeBtn").addEventListener("click", () => {
      $("adGateModal").classList.add("hidden");
      openPremiumCheckout();
    });
    $("adCancelBtn").addEventListener("click", () => {
      $("adGateModal").classList.add("hidden");
      pendingAdWatch = null;
    });
    $("adWatchBtn").addEventListener("click", async () => {
      const btn = $("adWatchBtn");
      const sdk = getMonetagSdkFunc();
      btn.disabled = true;
      btn.textContent = "Loading ad...";
      try {
        if (sdk) {
          await sdk();
          const m = state.config.monetag || {};
          if (m.rewarded_mode && m.rewarded_mode !== "every") {
            localStorage.setItem(LS_REWARDED_TS, String(Date.now()));
          }
        }
      } catch (_) {
        // Proceed gracefully if ad blocked/unavailable
      } finally {
        btn.disabled = false;
        btn.textContent = "▶️ Watch Short Ad & Play";
        $("adGateModal").classList.add("hidden");
        const target = pendingAdWatch;
        pendingAdWatch = null;
        if (target) openPlayer(target.mediaType, target.id, true);
      }
    });
  }

  async function init() {
    try {
      const cfg = await api("/api/config");
      state.config = cfg;
      $("brandLogo").textContent = (cfg.brand || "StreamFlix").toUpperCase();
    } catch (_) {}

    bindEvents();
    handleRoute(location.pathname);

    if (state.user && state.user.id) {
      await syncProfile();
      checkForceSub(true);
    }
    initInAppInterstitial();
  }

  init();
})();
