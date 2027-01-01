const initialParams = new URLSearchParams(window.location.search);
const requestedPlatform = initialParams.get("platform");
const initialPlatform = ["telegram", "whatsapp", "discord", "signal"].includes(requestedPlatform)
  ? requestedPlatform
  : "";
const requestedPeriod = initialParams.get("period");
const initialPeriod = ["today", "week", "month"].includes(requestedPeriod)
  ? requestedPeriod
  : "";
const requestedSort = initialParams.get("sort");
const initialSort = initialPeriod
  ? "newest"
  : ["curated", "newest", "popular"].includes(requestedSort)
    ? requestedSort
    : "popular";
const initialCategory = initialParams.get("category") || "";
const initialLanguage = initialParams.get("language") || "";
const initialQuery = (initialParams.get("q") || "").slice(0, 80);

const state = {
  meta: null,
  platform: initialPlatform,
  category: initialCategory,
  language: initialLanguage,
  query: initialQuery,
  sort: initialSort,
  period: initialPeriod,
  offset: 0,
  limit: 12,
  total: 0,
  adultAccess: false,
  requestId: 0,
};

const $ = (selector) => document.querySelector(selector);
const grid = $("#listing-grid");
const periodFilters = $("#period-filters");
const count = $("#result-count");
const emptyState = $("#empty-state");
const loadMore = $("#load-more");
const submitDialog = $("#submit-dialog");
const ageDialog = $("#age-dialog");
const form = $("#submission-form");
const formError = $("#form-error");
const formSuccess = $("#form-success");
const reportDialog = $("#report-dialog");
const reportForm = $("#report-form");
$("#sort-select").value = state.sort;
$("#search-input").value = state.query;
const t = (value) => window.gatherI18n?.t(value) ?? value;
const ADSTERRA_NATIVE_AD_SRC = "https://brijmohan.org/21/0f66fc106451b8830806ffdb553be719";
const ADSTERRA_NATIVE_AD_CONTAINER = "container-0f66fc106451b8830806ffdb553be719";
let nativeAdSlot = null;
let nativeAdAfterCard = null;
const numberLocale = () => ({
  hi: "hi-IN",
  es: "es",
  pt: "pt-BR",
  ru: "ru",
}[window.gatherI18n?.locale] || undefined);

function escapeHTML(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function platformBadge(platform) {
  return `<span class="platform-mini badge-${escapeHTML(platform)}"><img src="/static/platforms/${escapeHTML(platform)}.svg" alt="" aria-hidden="true"></span>`;
}

function placeNativeAd(append = false) {
  const cards = grid.querySelectorAll(".listing-card");
  if (cards.length < 6) return;

  if (!append || nativeAdAfterCard === null) {
    const maxPosition = Math.min(8, cards.length - 1);
    nativeAdAfterCard = window.gatherNativeAdPlacement?.choose(cards.length)
      ?? 4 + Math.floor(Math.random() * (maxPosition - 3));
  }

  if (!nativeAdSlot) {
    nativeAdSlot = document.createElement("aside");
    nativeAdSlot.className = "native-ad-slot";
    nativeAdSlot.setAttribute("aria-label", t("Advertisement"));
    const label = document.createElement("span");
    label.textContent = t("SPONSORED");
    const container = document.createElement("div");
    container.id = ADSTERRA_NATIVE_AD_CONTAINER;
    nativeAdSlot.append(label, container);
  }

  cards[Math.min(nativeAdAfterCard, cards.length - 1) - 1].after(nativeAdSlot);
  if (nativeAdSlot.dataset.loaderAdded) return;

  const script = document.createElement("script");
  script.async = true;
  script.fetchPriority = "high";
  script.dataset.cfasync = "false";
  script.src = ADSTERRA_NATIVE_AD_SRC;
  script.addEventListener("error", () => {
    console.error("Could not load the Adsterra native banner script.");
  }, { once: true });
  nativeAdSlot.dataset.loaderAdded = "true";
  nativeAdSlot.append(script);
}

function createListingCard(item) {
  const platform = t(state.meta.platforms[item.platform] || item.platform);
  const category = t(state.meta.categories[item.category] || item.category);
  const kind = t(state.meta.kinds[item.kind] || item.kind);
  const previewImage = item.preview_image_url
    ? `<img class="listing-avatar" src="${escapeHTML(item.preview_image_url)}" alt="" aria-hidden="true" loading="lazy" decoding="async" referrerpolicy="no-referrer">`
    : "";
  let host = "";
  try { host = new URL(item.url).host; } catch { host = t("Community link"); }
  const steps = item.verification_steps?.length || 0;
  const score = item.score === null ? "" : `<span class="review-score" title="${escapeHTML(t("An editorial score set by a Gather reviewer; not a safety guarantee."))}"><span class="score-dot">✳</span> ${Number(item.score)}/100 ${escapeHTML(t("reviewer score"))}</span>`;
  const scoreNote = item.score_note ? `<span class="score-note" data-i18n-preserve>${escapeHTML(item.score_note)}</span>` : "";
  const verificationDetails = item.verification_steps?.length
    ? `<span class="score-note">${escapeHTML(t("Checked:"))} <span data-i18n-preserve>${item.verification_steps.map(escapeHTML).join(" · ")}</span></span>`
    : "";
  const inviteOpens = Number(item.invite_opens_7d) || 0;
  const linkHealthWarning = item.link_health === "broken"
    ? '<p class="link-health-warning">This invite may be unavailable; it is flagged for review.</p>'
    : "";
  const detailUrl = `/listing/${encodeURIComponent(item.id)}`;
  return `
    <article class="listing-card platform-${escapeHTML(item.platform)}">
      <div class="listing-card-top">
        <span class="platform-badge badge-${escapeHTML(item.platform)}"><img src="/static/platforms/${escapeHTML(item.platform)}.svg" alt="" aria-hidden="true"></span>
        ${previewImage}
        <span class="listing-platform">${escapeHTML(platform)}</span>
        <span class="listing-type">${escapeHTML(kind)}</span>
      </div>
      <h3 class="listing-title"><a class="listing-title-link" data-i18n-preserve href="${detailUrl}">${escapeHTML(item.title)}</a></h3>
      <p class="listing-description" data-i18n-preserve>${escapeHTML(item.description)}</p>
      ${linkHealthWarning}
      <div class="listing-url" aria-label="${escapeHTML(t("Community link on {host}").replace("{host}", host))}">
        <span class="url-text">${escapeHTML(host)}</span><span class="url-go" aria-hidden="true">↗</span>
      </div>
      <a class="button button-primary listing-details" href="${detailUrl}" aria-label="${escapeHTML(t("View details for {title}").replace("{title}", item.title))}">
        ${escapeHTML(t("View details"))} <span aria-hidden="true">→</span>
      </a>
      <div class="listing-popularity" aria-label="${inviteOpens} ${escapeHTML(t("invite opens in the last 7 days"))}"><strong data-invite-open-count>${new Intl.NumberFormat(numberLocale()).format(inviteOpens)}</strong> ${escapeHTML(t("invite opens · 7 days"))}</div>
      <div class="listing-tags"><span class="listing-tag">${escapeHTML(category)}</span><span class="listing-tag">${escapeHTML(item.language.toUpperCase())}</span>${item.is_adult ? '<span class="listing-tag adult">18+</span>' : ""}</div>
      <div class="listing-card-bottom">
        <span class="verified-label ${item.is_verified ? "" : "unverified"}">${item.is_verified ? "✓ Admin verified" : "✓ Reviewed by admin"}</span>
        ${score}
      </div>
      ${scoreNote}
      ${verificationDetails}
      <button class="card-report" type="button" data-report="${escapeHTML(item.id)}">${escapeHTML(t("Report a problem"))}</button>
      ${item.is_verified ? `<span class="visually-hidden">${steps} ${escapeHTML(t("review checks passed. Admin review is not a guarantee of community content."))}</span>` : ""}
    </article>`;
}

function buildFilterButton(label, value, active, className, icon = "", platform = "") {
  return `<button class="${className}${platform ? ` platform-chip-${escapeHTML(platform)}` : ""}${active ? " active" : ""}" type="button" data-filter="${escapeHTML(value)}">${icon}${escapeHTML(t(label))}</button>`;
}

function renderFilters() {
  const platformContainer = $("#platform-filters");
  platformContainer.innerHTML = [
    buildFilterButton(t("All platforms"), "", !state.platform, "platform-chip"),
    ...Object.entries(state.meta.platforms).map(([key, label]) =>
      buildFilterButton(label, key, state.platform === key, "platform-chip", platformBadge(key), key)),
  ].join("");
  const categoryContainer = $("#category-list");
  categoryContainer.innerHTML = [
    buildFilterButton(t("Everything"), "", !state.category, "category-chip"),
    ...Object.entries(state.meta.categories).map(([key, label]) =>
      buildFilterButton(label, key, state.category === key, `category-chip${key === "adult" ? " adult-chip" : ""}`)),
  ].join("");
  updatePeriodFilters();
}

function updatePeriodFilters() {
  for (const link of periodFilters.querySelectorAll("[data-period]")) {
    const params = new URLSearchParams();
    if (state.platform) params.set("platform", state.platform);
    if (state.category) params.set("category", state.category);
    if (state.language) params.set("language", state.language);
    if (state.query) params.set("q", state.query);
    if (link.dataset.period) {
      params.set("period", link.dataset.period);
      params.set("sort", "newest");
    } else {
      params.set("sort", link.dataset.sort);
    }
    link.href = `/?${params}#discover`;

    const active = link.dataset.period === state.period
      && (!link.dataset.period ? state.sort === link.dataset.sort : true);
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function onFilterClick(event) {
  const button = event.target.closest("[data-filter]");
  if (!button) return;
  const parent = button.parentElement;
  const isPlatform = parent.id === "platform-filters";
  if (button.dataset.filter === "adult" && !state.adultAccess) {
    state.category = "adult";
    renderFilters();
    ageDialog.showModal();
    return;
  }
  if (isPlatform) state.platform = button.dataset.filter;
  else state.category = button.dataset.filter;
  state.offset = 0;
  renderFilters();
  loadListings();
}

$("#platform-filters").addEventListener("click", onFilterClick);
$("#category-list").addEventListener("click", onFilterClick);
grid.addEventListener("error", (event) => {
  if (event.target.matches?.(".listing-avatar")) event.target.hidden = true;
}, true);

async function loadListings(append = false) {
  const requestId = ++state.requestId;
  if (!append) state.offset = 0;
  loadMore.disabled = true;
  if (!append) grid.innerHTML = `<div class="loading-state">${escapeHTML(t("Finding a few good places…"))}</div>`;
  const params = new URLSearchParams({
    limit: state.limit,
    offset: append ? state.offset : 0,
    sort: state.sort,
  });
  if (state.platform) params.set("platform", state.platform);
  if (state.category && state.category !== "adult") params.set("category", state.category);
  if (state.category === "adult") params.set("category", "adult");
  if (state.language) params.set("language", state.language);
  if (state.query) params.set("q", state.query);
  if (state.period) params.set("period", state.period);
  try {
    const response = await fetch(`/api/listings?${params}`, { headers: { Accept: "application/json" } });
    const data = await response.json();
    if (requestId !== state.requestId) return;
    if (!response.ok) throw new Error(data.detail || "Could not load the directory.");
    state.total = data.total;
    state.adultAccess = Boolean(data.adult_access);
    $("#directory-community-total").textContent = new Intl.NumberFormat(numberLocale()).format(data.total);
    if (append) grid.insertAdjacentHTML("beforeend", data.items.map(createListingCard).join(""));
    else grid.innerHTML = data.items.map(createListingCard).join("");
    placeNativeAd(append);
    count.textContent = data.total === 1
      ? `1 ${t("community")}`
      : `${new Intl.NumberFormat(numberLocale()).format(data.total)} ${t("communities")}`;
    emptyState.hidden = data.items.length !== 0 || append;
    loadMore.hidden = state.offset + data.items.length >= state.total;
    if (!state.total) count.textContent = t("A little quiet here");
    const activeFilters = [];
    if (state.platform) activeFilters.push(t(state.meta.platforms[state.platform]));
    if (state.category) activeFilters.push(t(state.meta.categories[state.category]));
    if (state.language) activeFilters.push(state.language.toUpperCase());
    if (state.query) activeFilters.push(`"${state.query}"`);
    if (state.period) {
      activeFilters.push(t({
        today: "New today",
        week: "This week",
        month: "This month",
      }[state.period]));
    }
    const activeFilterSummary = $("#active-filters");
    activeFilterSummary.textContent = activeFilters.length
      ? `${t("Filtered by:")} ${activeFilters.join(" · ")}`
      : "";
    activeFilterSummary.hidden = activeFilters.length === 0;
  } catch (error) {
    if (requestId !== state.requestId) return;
    grid.innerHTML = `<div class="loading-state error-state">${escapeHTML(t(error.message))}<br><button class="button button-more" id="retry-listings" type="button">${escapeHTML(t("Try again"))}</button></div>`;
    $("#retry-listings")?.addEventListener("click", () => loadListings());
  } finally {
    if (requestId === state.requestId) loadMore.disabled = false;
  }
}

function openSubmitDialog() {
  formError.hidden = true;
  formSuccess.hidden = true;
  submitDialog.showModal();
}

function setOptions(select, entries) {
  const placeholder = select.options[0];
  select.replaceChildren(placeholder);
  for (const [key, label] of Object.entries(entries)) {
    const option = document.createElement("option");
    option.value = key;
    option.textContent = t(label);
    select.append(option);
  }
}

async function loadMeta() {
  const response = await fetch("/api/meta");
  if (!response.ok) throw new Error("Could not load directory settings.");
  state.meta = await response.json();
  if (state.category && !Object.hasOwn(state.meta.categories, state.category)) {
    state.category = "";
  }
  const platformTotal = Object.keys(state.meta.platforms).length;
  const topicTotal = Object.keys(state.meta.categories).length;
  $("#directory-platform-total").textContent = platformTotal;
  $("#directory-topic-total").textContent = topicTotal;
  $("#topic-category-total").textContent = `${new Intl.NumberFormat(numberLocale()).format(topicTotal)} ${t("categories")}`;
  renderFilters();
  setOptions(form.elements.platform, state.meta.platforms);
  setOptions(form.elements.kind, state.meta.kinds);
  setOptions(form.elements.category, state.meta.categories);
  await loadLanguages();
  if (state.meta.contact_email) {
    const contactLink = $("#contact-link");
    contactLink.href = `mailto:${encodeURIComponent(state.meta.contact_email)}`;
    contactLink.textContent = t("Contact");
  }
  await loadListings();
  if (!state.adultAccess) ageDialog.showModal();
}

async function loadLanguages() {
  const response = await fetch("/api/languages", {
    headers: { Accept: "application/json" },
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || "Could not load available languages.");
  const select = $("#language-select");
  const selected = state.language;
  select.replaceChildren(new Option(t("All languages"), ""));
  for (const language of data.languages) {
    select.append(new Option(language.toUpperCase(), language));
  }
  state.language = data.languages.includes(selected) ? selected : "";
  select.value = state.language;
  updatePeriodFilters();
}

$("#search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  state.query = $("#search-input").value.trim();
  state.offset = 0;
  updatePeriodFilters();
  loadListings();
  $("#discover").scrollIntoView({ behavior: "smooth" });
});

$("#sort-select").addEventListener("change", () => {
  state.sort = $("#sort-select").value;
  state.period = "";
  updatePeriodFilters();
  state.offset = 0;
  loadListings();
});

$("#language-select").addEventListener("change", () => {
  state.language = $("#language-select").value;
  updatePeriodFilters();
  state.offset = 0;
  loadListings();
});

loadMore.addEventListener("click", () => {
  state.offset += state.limit;
  loadListings(true);
});

["#open-submit-top", "#open-submit-banner", "#open-submit-empty"].forEach((selector) => {
  $(selector).addEventListener("click", openSubmitDialog);
});
$("#close-submit").addEventListener("click", () => submitDialog.close());
submitDialog.addEventListener("click", (event) => {
  if (event.target === submitDialog) submitDialog.close();
});

form.elements.description.addEventListener("input", () => {
  $("#description-count").textContent = form.elements.description.value.length;
});

form.elements.category.addEventListener("change", () => {
  if (form.elements.category.value === "adult") form.elements.is_adult.checked = true;
});
form.elements.is_adult.addEventListener("change", () => {
  if (form.elements.is_adult.checked) form.elements.category.value = "adult";
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  formError.hidden = true;
  formSuccess.hidden = true;
  const button = $("#submit-button");
  button.disabled = true;
  button.textContent = "Sending for review…";
  const data = Object.fromEntries(new FormData(form));
  data.is_adult = form.elements.is_adult.checked;
  try {
    const response = await fetch("/api/submissions", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(data),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(t(result.detail || "Your link could not be submitted."));
    formSuccess.hidden = false;
    formSuccess.textContent = t(result.message);
    form.reset();
    $("#description-count").textContent = "0";
  } catch (error) {
    formError.hidden = false;
    formError.textContent = t(error.message);
  } finally {
    button.disabled = false;
    button.innerHTML = `${escapeHTML(t("Send for review"))} <span aria-hidden="true">→</span>`;
  }
});

$("#confirm-age").addEventListener("click", async () => {
  const button = $("#confirm-age");
  const error = $("#age-error");
  error.hidden = true;
  button.disabled = true;
  try {
    const response = await fetch("/api/adult/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirmed: true }),
    });
    if (!response.ok) throw new Error(t("We could not save your age confirmation. Please try again."));
    state.adultAccess = true;
    ageDialog.close();
    renderFilters();
    loadLanguages().catch((error) => {
      console.error("Could not refresh available languages.", error);
    });
    loadListings();
  } catch (requestError) {
    error.textContent = t(requestError.message);
    error.hidden = false;
  } finally {
    button.disabled = false;
  }
});

$("#menu-toggle").addEventListener("click", () => {
  const nav = document.querySelector(".header-nav");
  const open = nav.classList.toggle("open");
  $("#menu-toggle").setAttribute("aria-expanded", String(open));
});

document.addEventListener("click", (event) => {
  const reportButton = event.target.closest("[data-report]");
  if (!reportButton) return;
  reportForm.reset();
  reportForm.elements.listing_id.value = reportButton.dataset.report;
  $("#report-error").hidden = true;
  $("#report-success").hidden = true;
  reportDialog.showModal();
});

$("#close-report").addEventListener("click", () => reportDialog.close());
reportDialog.addEventListener("click", (event) => {
  if (event.target === reportDialog) reportDialog.close();
});
reportForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const errorBox = $("#report-error");
  const successBox = $("#report-success");
  errorBox.hidden = true;
  successBox.hidden = true;
  const submitButton = reportForm.querySelector('button[type="submit"]');
  submitButton.disabled = true;
  const payload = Object.fromEntries(new FormData(reportForm));
  try {
    const response = await fetch("/api/reports", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(t(result.detail || "Your report could not be sent."));
    successBox.hidden = false;
    successBox.textContent = t(result.message);
    reportForm.reset();
  } catch (error) {
    errorBox.hidden = false;
    errorBox.textContent = t(error.message);
  } finally {
    submitButton.disabled = false;
  }
});

$("#decline-age").addEventListener("click", () => {
  ageDialog.close();
  if (state.category === "adult") {
    state.category = "";
    renderFilters();
  }
});

loadMeta().catch((error) => {
  grid.innerHTML = `<div class="loading-state error-state">${escapeHTML(error.message)}</div>`;
});
