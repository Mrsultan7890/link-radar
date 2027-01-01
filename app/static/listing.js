const container = document.querySelector("#listing-detail");
const listingId = window.location.pathname.split("/").filter(Boolean).at(-1);
const ADSTERRA_POPUNDER_URL = "https://ahuramazda.org/1/d9d1299517f0b4640539b527d8345a0d";
const ADSTERRA_POPUNDER_STORAGE_KEY = "gather_adsterra_popunder_last_loaded";
const ADSTERRA_POPUNDER_COOLDOWN_MS = 4 * 60 * 60 * 1_000;
const t = (value) => window.gatherI18n?.t(value) ?? value;
const numberLocale = () => window.gatherI18n?.locale === "hi" ? "hi-IN" : undefined;

function escapeHTML(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function loadPopunderAfterJoinClick() {
  if (document.querySelector("script[data-gather-adsterra-popunder]")) return;

  const now = Date.now();
  try {
    const storedValue = localStorage.getItem(ADSTERRA_POPUNDER_STORAGE_KEY);
    const lastLoaded = storedValue ? Number(storedValue) : Number.NaN;
    if (Number.isFinite(lastLoaded) && now - lastLoaded < ADSTERRA_POPUNDER_COOLDOWN_MS) {
      return;
    }
    localStorage.setItem(ADSTERRA_POPUNDER_STORAGE_KEY, String(now));
  } catch (error) {
    console.warn("Adsterra Popunder skipped because local storage is unavailable.", error);
    return;
  }

  const script = document.createElement("script");
  script.dataset.gatherAdsterraPopunder = "true";
  script.dataset.cfasync = "false";
  script.src = ADSTERRA_POPUNDER_URL;
  script.addEventListener("error", () => {
    console.error("Could not load the Adsterra Popunder script.");
  }, { once: true });
  document.head.append(script);
}

async function loadListing() {
  try {
    const [listingResponse, metaResponse] = await Promise.all([
      fetch(`/api/listings/${encodeURIComponent(listingId)}`, {
        headers: { Accept: "application/json" },
      }),
      fetch("/api/meta", { headers: { Accept: "application/json" } }),
    ]);
    const listing = await listingResponse.json();
    const meta = await metaResponse.json();
    if (!listingResponse.ok) {
      throw new Error(t(listing.detail || "This community could not be found."));
    }
    if (!metaResponse.ok) throw new Error(t("Could not load community details."));

    renderListing(listing, meta);
  } catch (error) {
    container.innerHTML = `
      <section class="detail-error">
        <span class="detail-error-mark" aria-hidden="true">⌕</span>
        <h1>${escapeHTML(t("We couldn’t find that community."))}</h1>
        <p>${escapeHTML(error.message)}</p>
        <a class="button button-primary" href="/#discover">${escapeHTML(t("Back to communities"))}</a>
      </section>`;
  }
}

function renderListing(item, meta) {
  const platform = t(meta.platforms[item.platform] || item.platform);
  const category = t(meta.categories[item.category] || item.category);
  const kind = t(meta.kinds[item.kind] || item.kind);
  const inviteOpens = Number(item.invite_opens_7d) || 0;
  const score = item.score === null
    ? ""
    : `<p class="detail-score"><span aria-hidden="true">✳</span> ${Number(item.score)}/100 ${escapeHTML(t("reviewer score"))}</p>`;
  const scoreNote = item.score_note
    ? `<p class="detail-score-note" data-i18n-preserve>${escapeHTML(item.score_note)}</p>`
    : "";
  const checks = item.verification_steps?.length
    ? `<section class="detail-review"><h2>${escapeHTML(t("What reviewers checked"))}</h2><ul>${item.verification_steps.map((step) => `<li data-i18n-preserve>${escapeHTML(step)}</li>`).join("")}</ul></section>`
    : "";
  const linkWarning = item.link_health === "broken"
    ? `<p class="link-health-warning detail-link-warning">${escapeHTML(t("This invite may be unavailable; it is flagged for review."))}</p>`
    : "";
  const smartlinkUrl = container.dataset.smartlinkUrl;
  const sponsoredOffer = !item.is_adult && smartlinkUrl
    ? `<aside class="detail-sponsored-offer" aria-label="${escapeHTML(t("Advertisement"))}">
        <span>${escapeHTML(t("SPONSORED"))}</span>
        <a class="button button-outline" href="${escapeHTML(smartlinkUrl)}" target="_blank" rel="sponsored nofollow noopener noreferrer">
          ${escapeHTML(t("View sponsored offer"))} <span aria-hidden="true">↗</span>
        </a>
      </aside>`
    : "";

  document.title = `${item.title} | Gather`;
  document.querySelector('meta[property="og:title"]').content = `${item.title} | Gather`;
  document.querySelector('meta[property="og:description"]').content = item.description;
  container.innerHTML = `
    <article class="detail-panel">
      <header class="detail-heading">
        <div class="detail-avatar" aria-hidden="true">
          <span class="platform-badge detail-platform-icon badge-${escapeHTML(item.platform)}"><img src="/static/platforms/${escapeHTML(item.platform)}.svg" alt="" aria-hidden="true"></span>
          <img class="detail-community-image" alt="" loading="eager" decoding="async" referrerpolicy="no-referrer">
        </div>
        <div class="detail-heading-copy">
          <div class="detail-eyebrow">
            <span class="detail-platform">${escapeHTML(platform)}</span>
            ${item.is_adult ? '<span class="listing-tag adult">18+</span>' : ""}
          </div>
          <h1 data-i18n-preserve>${escapeHTML(item.title)}</h1>
          <p class="detail-kind">${escapeHTML(kind)} · ${escapeHTML(category)} · ${escapeHTML(item.language.toUpperCase())}</p>
        </div>
      </header>
      <div class="detail-content">
        ${linkWarning}
        <section class="detail-description">
          <h2>${escapeHTML(t("About this community"))}</h2>
          <p data-i18n-preserve>${escapeHTML(item.description)}</p>
        </section>
        <div class="detail-tags">
          <span class="listing-tag">${escapeHTML(category)}</span>
          <span class="listing-tag">${escapeHTML(item.language.toUpperCase())}</span>
          ${item.is_adult ? '<span class="listing-tag adult">18+</span>' : ""}
        </div>
        <p class="detail-popularity"><strong>${new Intl.NumberFormat(numberLocale()).format(inviteOpens)}</strong> ${escapeHTML(t("invite opens in the last 7 days"))}</p>
        ${score}${scoreNote}${checks}
        <div class="detail-actions">
          <a class="button button-primary detail-join" href="${escapeHTML(item.url)}" data-listing-id="${escapeHTML(item.id)}" target="_blank" rel="noopener noreferrer nofollow">
            ${escapeHTML(t("Join on {platform}").replace("{platform}", platform))} <span aria-hidden="true">↗</span>
          </a>
          ${sponsoredOffer}
          <p>${escapeHTML(t("Gather will open the community on {platform}. Its owners set the rules and membership.").replace("{platform}", platform))}</p>
        </div>
      </div>
    </article>`;

  const image = container.querySelector(".detail-community-image");
  if (item.preview_image_url) {
    image.addEventListener("load", () => {
      container.querySelector(".detail-platform-icon").hidden = true;
      image.classList.add("loaded");
    }, { once: true });
    image.src = item.preview_image_url;
  }

  container.querySelector(".detail-join").addEventListener("click", (event) => {
    const link = event.currentTarget;
    loadPopunderAfterJoinClick();
    fetch(`/api/listings/${encodeURIComponent(link.dataset.listingId)}/invite-open`, {
      method: "POST",
      headers: { Accept: "application/json" },
      keepalive: true,
    }).catch((error) => {
      console.error("Could not record invite open.", error);
    });
  });
}

document.querySelector("#menu-toggle").addEventListener("click", () => {
  const nav = document.querySelector(".header-nav");
  const open = nav.classList.toggle("open");
  document.querySelector("#menu-toggle").setAttribute("aria-expanded", String(open));
});

loadListing();
