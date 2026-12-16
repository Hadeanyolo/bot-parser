const bridge = window.AstrBotPluginView;
const queryStatus = document.getElementById("query-status");
const refresh = document.getElementById("refresh");

async function loadStatus() {
  refresh.disabled = true;
  queryStatus.textContent = "正在查询宿主状态……";
  try {
    await bridge.ready();
    const state = await bridge.apiGet("rendering");
    document.getElementById("dependency").textContent = state.dependency === "installed"
      ? `installed（版本 ${state.version || "未知"}）` : "missing（未安装）";
    document.getElementById("render-path").textContent = `${state.render_path}（本版本未实现）`;
    document.getElementById("cards").textContent = state.cards_requested ? "已开启，但当前不生效" : "已关闭";
    queryStatus.textContent = "状态已读取；本页面仅提供只读查询和安装说明。";
  } catch {
    queryStatus.textContent = "无法读取状态。请从已登录的 AstrBot 插件详情页打开此视图后重试。";
    document.getElementById("dependency").textContent = "查询失败，实际状态未知";
    document.getElementById("cards").textContent = "未知";
  } finally {
    refresh.disabled = false;
  }
}

refresh.addEventListener("click", loadStatus);
await loadStatus();
