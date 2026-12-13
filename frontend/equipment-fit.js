(() => {
  const dialog = $("equipmentFitDialog");
  const owned = $("equipmentFitOwned");
  const order = $("equipmentFitOrder");
  const note = $("equipmentFitRankNote");
  const rows = $("equipmentFitRows");
  const more = $("equipmentFitMore");
  const rankStatus = $("equipmentFitRankStatus");
  const inventoryPage = $("equipmentFitPage");
  const inventoryItems = $("equipmentFitItems");
  const inventoryStatus = $("equipmentFitItemsStatus");
  const set = $("equipmentFitSet");
  const level = $("equipmentFitLevel");
  const rarity = $("equipmentFitRarity");
  const slot = $("equipmentFitSlot");
  const sort = $("equipmentFitSort");
  const filters = [set, level, rarity, slot, sort];
  const pager = $("equipmentFitPager");
  const prev = $("equipmentFitPrev");
  const next = $("equipmentFitNext");

  const visibleCount = 5;
  const obtainedDate = new Intl.DateTimeFormat("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  let opened = null;
  let itemsRequest;
  let currentPage = 1;

  const issueText = {
    display_precision: "按装备卡片的显示值估算",
    equipment_unknown: "当前资料中没有这件装备的部位或等级",
    set_unknown: "套装资料缺失",
    set_conflict: "实际套装与当前装备目录有出入",
    main_unknown: "主属性资料缺失",
    subs_unknown: "当前副属性资料不完整",
    roll_rules_unknown: "这个等级或品阶缺少副属性参考档",
    usage_unavailable: "缺少可比较的副属性，已按纯适配度排序",
    candidate_incomplete: "装备信息不足，已显示纯适配度",
    snapshot_incomplete: "账号资料不完整或连接已断开，已显示纯适配度。请刷新账号资料后重试",
  };
  const conditions = {
    target_debuff: "暴怒效果要求目标至少有 1 个负向状态",
    single_target: "贯穿效果用于单目标攻击，相同套装效果不叠加",
    lost_health: "复仇的额外速度取决于已损失生命",
    flanking_attack: "发动追击时才有追击伤害加成",
    eligible_hit: "反击需要符合触发条件的受击",
    battle_start: "免疫在开战前生效，相同套装效果不叠加",
    injury_target: "创伤取决于伤害和目标资格",
    damage_healing: "吸血的回复量取决于可触发伤害和已损失生命",
  };

  function cardPayload(card) {
    const equipment = {source: "card", staticId: card.staticID, level: card.level, slot: card.slot,
      rarity: card.classLV, enhance: card.enhance, main: card.mainProp};
    if (card.subPropsKnown ?? Array.isArray(card.subProps)) equipment.subs = card.subProps;
    if (card.setKnown ?? Object.hasOwn(card, "set")) equipment.setId = card.set;
    return equipment;
  }

  function reasonText(reason, card, row) {
    const stat = [card.mainProp, ...(card.subProps || [])].find(prop => prop?.type === reason.stat);
    const statLabel = stat?.label || reason.stat;
    const statValue = stat?.text ? ` ${stat.text}` : "";
    const set = `${card.setCN || reason.setId}套装`;
    switch (reason.code) {
      case "main_fit": return `${statLabel}主属性符合流派需求`;
      case "main_alternative": return `${statLabel}主属性可作备选`;
      case "main_low": return `${statLabel}主属性优先级较低`;
      case "stat_helpful": return `${statLabel}${statValue}有收益`;
      case "low_use": return `${statLabel}${statValue}贡献较低`;
      case "invalid_stat": return `${statLabel}${statValue}无收益`;
      case "invalid_set": return `${set}的加成无收益`;
      case "preferred_set": return `${set}契合 · ${reason.pieces} 件生效`;
      case "alternative_set": return `${set}可作备选 · ${reason.pieces} 件生效`;
      case "off_set": return "可作散件，保留核心四件套";
      case "low_set_fit": return `${set}与流派搭配较少`;
      case "set_condition": return conditions[reason.condition] || "套装效果取决于战斗条件";
      case "skill_evidence": return `流派参考技能 ${row.skillName || reason.skillId}${reason.awakened ? "（含觉醒效果）" : ""}`;
      case "community_build": return `参考烟雨阁强度表第 ${reason.row} 行配装 · ${reason.updatedOn}`;
      case "debuff_evidence": return `技能 ${reason.skillId} 有受抗性判定的减益`;
      case "guaranteed_crit": return "已识别攻击命中时必定暴击，暴击率无收益";
      case "no_crit": return `已识别攻击无法暴击，双暴无收益（${reason.skillId}）`;
      case "community_tier": return `社区综合强度 ${reason.tier} · 排序加分 +${((row.rankPoints - row.fitPoints) / 100).toFixed(2)} · ${reason.updatedOn || ""}`;
      default: return "";
    }
  }

  const panelNames = {Attack: "攻击力", HP: "生命值", Defence: "防御力", Speed: "速度",
    CriticalRate: "暴击率", CriticalDamageRate: "暴击伤害", EffectHitRate: "效果命中", ResistanceRate: "效果抵抗"};
  const signed = value => (value > 0 ? "+" : "") + value;
  const score = points => (points / 100).toFixed(2);

  function swapText(row) {
    if (row.upgradeStatus === "equipped") return "当前穿戴 · 无变化";
    if (row.upgradeStatus === "conditional_set") return "收益待估 · 套装效果变化";
    if (row.upgradePoints == null) return "收益待估 · 穿戴资料不完整";
    return `目标进度 ${signed(score(row.upgradePoints))} 个百分点`;
  }

  function swapDetails(row) {
    if (!row.statDeltas) return ["请刷新账号资料后重试"];
    const lines = [row.previous ? `同槽原装备 · ${row.previous}` : "同槽原为空位"];
    if (row.skillLevelsAssumed) lines.push("未记录等级的技能按 1 级估算");
    for (const [label, sets] of [["组成", row.setsActivated], ["失去", row.setsLost]]) {
      for (const s of sets) lines.push(`${label}${s.name} ${s.pieces} 件套 × ${s.count}${s.condition ? " · " + conditions[s.condition] : ""}`);
    }
    if (!row.statDeltas.length) lines.push("基础面板无变化");
    for (const change of row.statDeltas) {
      const unit = change.stat.endsWith("Rate") ? "%" : "";
      const target = change.target.replace(/^(\d+)/, "$1" + unit);
      const goal = change.weighted ? `${change.guide ? "社区目标" : "参考目标"} ${target} · 进度 ${signed(change.progressDelta)} 个百分点` : "不计入该流派收益";
      lines.push(`${panelNames[change.stat]} ${change.before}${unit} → ${change.after}${unit}（${signed(change.delta)}${unit}） · ${goal}`);
    }
    const overflow = row.critOverflow;
    if (overflow?.before || overflow?.after) lines.push(`暴击率溢出 ${overflow.before}% → ${overflow.after}% · 超过 100% 的部分不计收益`);
    return lines;
  }

  function renderRanks(view) {
    const result = view.result;
    const upgrade = result.resolvedMode === "upgrade";
    const matches = result.rows || [];
    const displayed = view.expanded ? matches : matches.slice(0, visibleCount);
    const incomplete = (result.issues || []).map(issue => issueText[issue]).filter(Boolean);
    if (result.unevaluatedCount) incomplete.push(`${result.unevaluatedCount} 位角色待评估`);
    if (upgrade) {
      if (result.noImprovement) incomplete.push("已评估角色暂无净提升");
      if (result.pendingCount) incomplete.push(`${result.pendingCount} 位收益待估`);
      incomplete.push("只估算接收者的单人面板目标进度，未计队友和战斗触发效果");
      if (result.wearer) incomplete.push(`从${result.wearer}移出时请留意原配装`);
      incomplete.push("读取于 " + new Date(result.snapshotAsOf).toLocaleTimeString("zh-CN"));
    }
    if (result.sort === "usage") incomplete.push("按最佳流派的副属性有效强化占比排序");
    if (matches.some(row => row.reasons?.some(reason => reason.code === "community_tier"))) {
      incomplete.push("按近期社区综合评级小幅加权");
    }
    note.textContent = incomplete.join(" · ");
    note.hidden = !incomplete.length;
    if (matches.length) {
      rankStatus.textContent = `找到 ${matches.length} 位角色 · ${upgrade ? "同槽替换估算" : "单件配装估算"}`;
    } else if (result.status === "unavailable") {
      rankStatus.textContent = "资料不足，暂时无法生成排行";
    } else {
      rankStatus.textContent = owned.checked ? "已拥有角色中暂无明确适配结果" : "暂无明确适配角色";
    }
    rows.innerHTML = displayed.map(row => {
      const explanations = (row.reasons || []).map(reason => reasonText(reason, view.card, row)).filter(Boolean);
      const usage = row.rolls > 0 ? `副属性利用率 ${(row.subPoints / 100).toFixed(1)}%` : "";
      const invalid = row.invalidRolls > 0 ? `完全无效占 ${(100 * row.invalidRolls / row.rolls).toFixed(1)}%` : "";
      const fitLabel = `适配度 ${score(row.fitPoints)}`;
      const short = upgrade ? swapText(row) : [result.sort === "usage" ? usage : fitLabel,
        invalid || explanations[0] || usage].filter(Boolean).join(" · ");
      if (usage) {
        if (invalid) explanations.unshift(`副属性中${invalid}`);
        explanations.unshift(`折合满值强化 ${row.rolls.toFixed(2)} 次，有效 ${row.effectiveRolls.toFixed(2)} 次，浪费 ${row.wastedRolls.toFixed(2)} 次`);
        for (const stat of row.statUsage) {
          const prop = view.card.subProps.find(p => p.type === stat.stat);
          explanations.push(`${prop?.label || stat.stat} ${prop?.text || ""} · 利用 ${(100 * stat.usage).toFixed(1)}% · 浪费 ${stat.wasted.toFixed(2)} 次`);
        }
      }
      explanations.unshift([fitLabel, row.mainPoints != null && `主属性 ${score(row.mainPoints)}`,
        row.setPoints != null && `套装 ${score(row.setPoints)}`, usage].filter(Boolean).join(" · "));
      if (row.rankLimit != null) explanations.unshift(`主属性限制 · 适配度最高 ${score(row.rankLimit)}`);
      if (upgrade) explanations.unshift(...swapDetails(row), "以下为单件参考，未扣除现有装备影响");
      const identity = upgrade ? [row.level && `Lv.${row.level}`, row.stars && `${row.stars}★`, row.copy && `#${row.copy}`].filter(Boolean).join(" ") : "";
      const color = row.upgradePoints > 0 ? "fit-positive" : row.upgradePoints < 0 ? "fit-negative" : "";
      const avatar = row.avatar ? `<img class="fit-avatar" src="${filterEscape(row.avatar)}" alt="" loading="lazy">` : "";
      return `<li><details><summary>
        <span class="fit-rank-number" aria-label="第 ${row.rank} 名">${row.rank}</span>
        <span class="fit-avatar-wrap"><span aria-hidden="true">${filterEscape(row.name.slice(0, 1))}</span>${avatar}</span>
        <span class="fit-role-copy"><strong>${filterEscape(row.name)} ${filterEscape(identity)}</strong><small class="${color}">${filterEscape(short)}</small></span>
        <span class="fit-profile">${filterEscape(row.profileLabel)}</span>
      </summary><ul>${explanations.map(value => `<li>${filterEscape(value)}</li>`).join("")}</ul></details></li>`;
    }).join("");
    rows.querySelectorAll("img").forEach(img => img.addEventListener("error", () => img.remove(), {once: true}));
    more.hidden = matches.length <= visibleCount;
    more.textContent = view.expanded ? "收起名单" : `查看全部 ${matches.length} 位`;
    more.setAttribute("aria-expanded", String(view.expanded));
  }

  function renderSummary(view) {
    const {card, wearer} = view;
    const meta = [card.level != null && `${card.level} 级`, card.tierName, card.slotCN,
      typeof card.enhance === "number" && `+${card.enhance}`, card.setCN && `${card.setCN}套装`].filter(Boolean);
    $("equipmentFitSummary").innerHTML = `${equipCardHTML(card)}<p class="fit-item-meta">${filterEscape(meta.join(" · "))}</p>
      ${wearer ? `<p class="fit-item-meta">当前穿戴 · ${filterEscape(wearer)}</p>` : ""}`;
  }

  async function loadRanks() {
    const view = opened;
    if (!view || !dialog.open) return;
    view.request?.abort();
    const request = new AbortController();
    view.request = request;
    view.result = null;
    view.expanded = false;
    rows.replaceChildren();
    more.hidden = true;
    note.hidden = true;
    rankStatus.textContent = "正在匹配角色…";
    const current = () => opened === view && dialog.open && view.request === request && !request.signal.aborted;
    try {
      const result = await api("/api/equipment-fit/rank", {
        mode: order.value === "upgrade" ? "upgrade" : "fit", sort: order.value,
        candidateScope: owned.checked ? "owned" : "all",
        account: owned.checked || view.instanceId ? view.account : null,
        equipment: view.instanceId ? {source: "inventory", instanceId: view.instanceId} : cardPayload(view.card),
      }, {signal: request.signal});
      if (!current()) return;
      if (result.equipmentCard) {
        view.card = result.equipmentCard;
        if ("wearer" in result) view.wearer = result.wearer;
        renderSummary(view);
      }
      view.result = result;
      renderRanks(view);
    } catch (error) {
      if (current()) rankStatus.textContent = `无法加载推荐：${error.message}`;
    }
  }

  window.openEquipmentFit = (card, trigger, item = null) => {
    if (!card) return;
    opened?.request?.abort();
    opened = {card, trigger, account: activeAccount || null, instanceId: item?.instanceId, wearer: item?.wearer};
    order.value = "combined";
    order.querySelector('[value="upgrade"]').disabled = !opened.account;
    owned.checked = false;
    owned.disabled = !opened.account;
    renderSummary(opened);
    if (!dialog.open) dialog.showModal();
    loadRanks();
  };

  $("equipmentFitClose").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", event => { if (event.target === dialog) dialog.close(); });
  dialog.addEventListener("close", () => {
    if (dialog.open || !opened) return;
    const {request, trigger} = opened;
    opened = null;
    request?.abort();
    if (trigger?.isConnected && trigger.getClientRects().length) trigger.focus({preventScroll: true});
  });
  owned.addEventListener("change", loadRanks);
  order.addEventListener("change", () => {
    if (!opened) return;
    if (order.value === "upgrade") {
      opened.previousOwned = owned.checked;
      owned.checked = owned.disabled = true;
    } else if (opened.previousOwned != null) {
      owned.checked = opened.previousOwned;
      owned.disabled = !opened.account;
      delete opened.previousOwned;
    }
    loadRanks();
  });
  more.addEventListener("click", () => {
    if (!opened?.result) return;
    opened.expanded = !opened.expanded;
    renderRanks(opened);
    if (!opened.expanded) more.scrollIntoView({block: "nearest"});
  });

  function updateOptions(select, options) {
    const current = [...select.options].slice(1);
    if (current.length === options.length && current.every((option, index) =>
      option.value === String(options[index].value) && option.text === options[index].label)) return;
    const selected = select.value;
    select.replaceChildren(new Option("全部", ""), ...options.map(({label, value}) => new Option(label, value)));
    select.value = options.some(option => String(option.value) === selected) ? selected : "";
  }

  function inventorySortDetail(item, order) {
    if (order.startsWith("enhance-")) {
      return item.enhanceCount == null ? "加点次数未知" : `已加点 ${item.enhanceCount} 次`;
    }
    if (order.startsWith("obtained-")) {
      if (item.obtainedAt == null) return "获得时间未知";
      const label = item.obtainedAtEstimated ? "估算获得时间" : "获得时间";
      return `${label} ${obtainedDate.format(item.obtainedAt)}`;
    }
    return "";
  }

  window.loadEquipmentFitItems = async (page = 1) => {
    itemsRequest?.abort();
    inventoryItems.replaceChildren();
    pager.classList.add("hidden");
    const account = activeAccount;
    [...filters, $("equipmentFitReload")].forEach(control => { control.disabled = !account; });
    if (!account) {
      inventoryStatus.textContent = "请先登录账号，查看已有装备";
      return;
    }
    const request = new AbortController();
    itemsRequest = request;
    const order = sort.value;
    const query = new URLSearchParams({account, page, set: set.value,
      level: level.value, rarity: rarity.value, slot: slot.value, sort: order});
    const current = () => request === itemsRequest && !request.signal.aborted && activeAccount === account
      && !inventoryPage.classList.contains("hidden");
    inventoryStatus.textContent = "正在读取已有装备…";
    try {
      const result = await api(`/api/equipment-fit/items?${query}`, undefined, {signal: request.signal});
      if (!current()) return;
      const {items, total, pageSize} = result;
      updateOptions(set, result.filters.sets);
      updateOptions(level, result.filters.levels.map(value => ({value, label: `${value} 级`})));
      updateOptions(rarity, result.filters.rarities);
      currentPage = result.page;
      inventoryStatus.textContent = total ? `共 ${total} 件` : "这个范围内暂无装备";
      inventoryItems.innerHTML = items.map((item, index) => `<article class="fit-inventory-card">
        ${equipCardHTML(item.card)}
        <div class="fit-inventory-actions">
          <small>${[item.wearer || "未穿戴", inventorySortDetail(item, order)].filter(Boolean).map(filterEscape).join(" · ")}</small>
          <button class="tool-back fit-entry" type="button" data-fit-index="${index}" aria-haspopup="dialog">查看适配角色</button>
        </div></article>`).join("");
      inventoryItems.querySelectorAll("[data-fit-index]").forEach(trigger => {
        const item = items[Number(trigger.dataset.fitIndex)];
        trigger.addEventListener("click", () => openEquipmentFit(item.card, trigger, item));
      });
      const pages = Math.ceil(total / pageSize);
      $("equipmentFitPageNumber").textContent = `${currentPage} / ${pages}`;
      prev.disabled = currentPage <= 1;
      next.disabled = currentPage >= pages;
      pager.classList.toggle("hidden", pages <= 1);
    } catch (error) {
      if (current()) inventoryStatus.textContent = `无法读取装备：${error.message}`;
    }
  };

  $("equipmentFitBack").addEventListener("click", () => {
    itemsRequest?.abort();
    showToolboxHome();
  });
  $("equipmentFitReload").addEventListener("click", () => loadEquipmentFitItems(currentPage));
  filters.forEach(control => control.addEventListener("change", () => loadEquipmentFitItems()));
  prev.addEventListener("click", () => loadEquipmentFitItems(currentPage - 1));
  next.addEventListener("click", () => loadEquipmentFitItems(currentPage + 1));
  window.addEventListener("lucima:account-change", () => {
    itemsRequest?.abort();
    opened?.request?.abort();
    if (dialog.open) dialog.close();
    hideEquipPopup();
    inventoryItems.replaceChildren();
    if (!inventoryPage.classList.contains("hidden")) loadEquipmentFitItems();
  });
})();
