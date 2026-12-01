(function () {
  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function injectStyles() {
    if (document.getElementById("lip-dash-styles")) return;
    const style = document.createElement("style");
    style.id = "lip-dash-styles";
    style.textContent = `
      .lip-dash-bar-row { margin-bottom:12px; }
      .lip-dash-bar-head { display:flex; justify-content:space-between; font-size:13px; color:#0b0c0c; margin-bottom:5px; }
      .lip-dash-bar-track { height:8px; background:#f4f8fb; border-radius:0; overflow:hidden; border:1px solid #d2d6da; }
      .lip-dash-bar-fill { height:100%; background:#1d70b8; border-radius:0; transition:width .25s ease; }
      .lip-dash-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:14px; padding-top:14px; border-top:1px solid #d2d6da; }
      .lip-dash-pill { display:inline-block; padding:3px 9px; border-radius:0; font-size:11.5px; font-weight:600; background:#e8f1f8; color:#0f385c; border:1px solid #b5d2eb; }
      .lip-dash-pill.unfiled { background:#f3f2f1; color:#505a5f; border-color:#d2d6da; }
    `;
    document.head.appendChild(style);
  }

  function bindOverviewActions() {
    const overview = document.getElementById("view-overview");
    if (!overview) return;
    injectStyles();
    overview.querySelectorAll("[data-jump]").forEach((b) => {
      b.onclick = () => window.switchView(b.dataset.jump);
    });
  }

  async function loadAnalytics() {
    try {
      const res = await fetch("/api/admin/analytics");
      const d = await res.json();
      const k = d.knowledge || {};
      const gov = d.governance || {};

      const elGuardrails = document.getElementById("lip-kpi-guardrails");
      if (elGuardrails) {
        elGuardrails.innerHTML = `
          <div class="overview-kpi-label">Active Guardrails</div>
          <div class="overview-kpi-val">${gov.guardrails_active ?? 0} <span style="font-size:14px;font-weight:600;color:#1d70b8;">/ ${gov.guardrails_total ?? 0}</span></div>
          <div class="overview-kpi-sub">Enforced live on /api/chat</div>
        `;
      }

      const elAgents = document.getElementById("lip-kpi-agents");
      if (elAgents) {
        elAgents.innerHTML = `
          <div class="overview-kpi-label">Agents &amp; Personas</div>
          <div class="overview-kpi-val">${gov.agents_active ?? 0} <span style="font-size:14px;font-weight:600;color:#1d70b8;">Active</span></div>
          <div class="overview-kpi-sub">${gov.personas ?? 0} personas &middot; ${gov.users ?? 0} users</div>
        `;
      }

      const elKb = document.getElementById("lip-kpi-kb");
      if (elKb) {
        elKb.innerHTML = `
          <div class="overview-kpi-label">KB Organization</div>
          <div class="overview-kpi-val">${k.filed_documents ?? 0} <span style="font-size:14px;font-weight:600;color:#1d70b8;">/ ${k.documents ?? 0} filed</span></div>
          <div class="overview-kpi-sub">${(k.total_pages ?? 0).toLocaleString()} pages across ${k.folders ?? 0} folders</div>
        `;
      }

      const foldersBox = document.getElementById("lip-dash-folders");
      if (foldersBox) {
        const totalDocs = Math.max(1, k.documents || 0);
        const bars = [
          ...(d.folder_breakdown || []).map((f) => ({ name: f.name, count: f.count, muted: false })),
          { name: "Unfiled", count: k.unfiled_documents ?? 0, muted: true },
        ];
        foldersBox.innerHTML = bars
          .map((b) => {
            const pct = Math.round((b.count / totalDocs) * 100);
            return `
              <div class="lip-dash-bar-row">
                <div class="lip-dash-bar-head">
                  <span style="font-weight:${b.muted ? 500 : 600};color:${b.muted ? "#505a5f" : "#0b0c0c"};">${esc(b.name)}</span>
                  <span style="color:#1d70b8;font-weight:600;">${b.count} (${pct}%)</span>
                </div>
                <div class="lip-dash-bar-track">
                  <div class="lip-dash-bar-fill" style="width:${pct}%;${b.muted ? "background:#b1b4b6;" : ""}"></div>
                </div>
              </div>`;
          })
          .join("");
      }

      const recentBox = document.getElementById("lip-dash-recent");
      if (recentBox) {
        const recent = d.recent_documents || [];
        recentBox.innerHTML = recent.length
          ? recent
              .map(
                (doc) => `
                <tr>
                  <td style="font-weight:600;color:#0b0c0c;">${esc(doc.name)}</td>
                  <td style="color:#1d70b8;font-weight:600;">${doc.pages}</td>
                  <td><span class="lip-dash-pill ${doc.folder === "Unfiled" ? "unfiled" : ""}">${esc(doc.folder)}</span></td>
                </tr>`
              )
              .join("")
          : `<tr><td colspan="3" style="color:#505a5f;text-align:center;padding:20px;">No documents ingested yet.</td></tr>`;
      }
    } catch {}
  }

  function hookHooks() {
    if (typeof window.switchView === "function" && !window.switchView.__lipDashWrapped) {
      const origSwitch = window.switchView;
      window.switchView = function (view) {
        origSwitch(view);
        if (view === "overview") loadAnalytics();
      };
      window.switchView.__lipDashWrapped = true;
    }
    if (typeof window.loadOverview === "function" && !window.loadOverview.__lipDashWrapped) {
      const origLoad = window.loadOverview;
      window.loadOverview = function () {
        const res = origLoad.apply(this, arguments);
        loadAnalytics();
        return res;
      };
      window.loadOverview.__lipDashWrapped = true;
    }
  }

  function init() {
    bindOverviewActions();
    hookHooks();
    loadAnalytics();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
