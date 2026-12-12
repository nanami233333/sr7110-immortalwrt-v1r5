'use strict';
'require baseclass';
'require rpc';

const callSR7110Hw = rpc.declare({
	object: 'luci.sr7110-hw',
	method: 'status',
	expect: {}
});

function badge(text, color, bg) {
	return E('span', {
		'style': 'display:inline-block;padding:2px 8px;border-radius:10px;font-size:12px;font-weight:600;line-height:1.4;margin-right:6px;vertical-align:middle;color:' + color + ';background:' + bg + ';'
	}, text);
}

function formatBytes(b) {
	b = Number(b) || 0;
	if (b >= 1073741824)
		return (b / 1073741824).toFixed(2) + ' GiB';
	if (b >= 1048576)
		return (b / 1048576).toFixed(1) + ' MiB';
	if (b >= 1024)
		return (b / 1024).toFixed(1) + ' KiB';
	return b + ' B';
}

function renderTempBadge(tempStr) {
	if (!tempStr)
		return badge('N/A', '#666', 'rgba(128,128,128,0.15)');
	const t = parseFloat(tempStr);
	if (t >= 75)
		return badge(tempStr + ' °C（偏高）', '#fff', '#d9534f');
	if (t >= 60)
		return badge(tempStr + ' °C（温热）', '#fff', '#f0ad4e');
	return badge(tempStr + ' °C（正常）', '#fff', '#2e9e5b');
}

function renderRadioLine(tag, r) {
	if (!r || !r.up)
		return E('div', { 'style': 'margin:2px 0;opacity:0.75;' }, [
			badge(tag + ' 未启用', '#666', 'rgba(128,128,128,0.15)')
		]);
	const parts = [];
	if (r.channel)
		parts.push('信道 ' + r.channel + (r.freq_mhz ? ' (' + r.freq_mhz + ' MHz)' : ''));
	if (r.htmode || r.width)
		parts.push(r.htmode ? (r.htmode + (r.width ? ' / ' + r.width : '')) : r.width);
	if (r.txpower_dbm)
		parts.push('发射功率 ' + r.txpower_dbm + ' dBm');
	if (r.noise_dbm != null)
		parts.push('底噪 ' + r.noise_dbm + ' dBm');
	if (r.rxantenna)
		parts.push('RX链 0x' + parseInt(r.rxantenna, 10).toString(16));
	parts.push('在线 ' + (r.clients || 0) + ' 台');

	return E('div', { 'style': 'margin:3px 0;' }, [
		badge(tag, '#fff', tag === '5GHz' ? '#3b82f6' : '#0ea5e9'),
		E('span', {}, parts.join(' · '))
	]);
}

return baseclass.extend({
	title: '硬件芯片与流表加速状态',

	load: function() {
		return L.resolveDefault(callSR7110Hw(), {});
	},

	render: function(data) {
		if (!data || !data.cpu)
			return E('div', { 'class': 'alert-message warning' }, '未能获取 SR7110 硬件与加速状态。');

		const cpu = data.cpu || {};
		const wifi = data.wifi || {};
		const eth = data.ethernet || {};
		const npu = data.npu || {};
		const sw = data.sw_offload || {};

		// 1. CPU & Temperature
		const cpuNode = E('div', {}, [
			renderTempBadge(cpu.temp_c),
			E('span', { 'style': 'font-weight:500;' }, cpu.model || 'ZX279133'),
			E('div', { 'style': 'margin-top:3px;font-size:90%;opacity:0.85;' },
				'当前主频: ' + (cpu.cur_mhz ? (cpu.cur_mhz / 1000).toFixed(2) + ' GHz' : '?') +
				'（上限 ' + (cpu.max_mhz ? (cpu.max_mhz / 1000).toFixed(2) + ' GHz' : '?') +
				'） · 调速策略: ' + (cpu.governor || '?'))
		]);

		// 2. Wireless Chips
		const wifiNode = E('div', {}, [
			E('div', { 'style': 'font-weight:500;' },
				(wifi.chip || 'MediaTek MT7992 (BE5100)') + ' · 驱动 ' + (wifi.driver || 'mt7996e')),
			E('div', { 'style': 'margin:2px 0 4px;font-size:90%;opacity:0.85;' },
				'内存档位: ' + (wifi.mem_profile || '512 MiB DDR3 原生无 CMA')),
			renderRadioLine('5GHz', wifi.radio5g),
			renderRadioLine('2.4GHz', wifi.radio2g)
		]);

		// 3. Wired Chips & Active Ports
		const upPorts = (eth.ports || []).filter(function(p) { return p.up; }).map(function(p) {
			const spd = p.speed >= 1000 ? ((p.speed / 1000) + ' Gbps') : (p.speed + ' Mbps');
			return p.label + ' [' + spd + (p.duplex ? ' ' + p.duplex : '') + ']';
		});
		const wanModeLabel = (eth.wan_proto || '').toUpperCase() + ' (' + (eth.wan_l3 || eth.wan_dev || 'wan') + ')';
		const ethNode = E('div', {}, [
			E('div', { 'style': 'font-weight:500;' }, eth.soc_mac || 'ZTE ZX279133'),
			E('div', { 'style': 'margin-top:2px;font-size:90%;opacity:0.85;' },
				'2.5G PHY: ' + (eth.phy_2p5g || '2x RTL8221B-VB-CG') + ' · 千兆 PHY: ' + (eth.phy_1g || '2x GEPHY')),
			E('div', { 'style': 'margin-top:3px;font-size:90%;' }, [
				badge(eth.wan_up ? 'WAN 在线' : 'WAN 离线', '#fff', eth.wan_up ? '#2e9e5b' : '#888'),
				E('span', {}, '接入方式: ' + wanModeLabel + (upPorts.length ? ' · 已连接口: ' + upPorts.join('，') : ''))
			])
		]);

		// 4. NPU Hardware Offload
		const labels = { active: '已有硬件命中', installed: '规则已下发', standby: '硬卸载待命',
			bypassed: '软件流表', error: '硬件故障', waiting: '初始化中', disabled: '未检测到流表',
			unknown: '统计不可用', proxy: '代理保护', conflict: '卸载策略冲突' };
		const color = npu.state === 'active' ? '#22834a' :
			(['error', 'conflict'].includes(npu.state) ? '#bb3322' : '#486583');
		const npuBadge = badge(labels[npu.state] || '未知', '#fff', color);

		const wanEngList = npu.wan_engines || [];
		const wanEngMode = wanEngList.length >= 2 ? ('双/多WAN: ' + wanEngList.join(' + ')) :
			(wanEngList.length === 1 ? ('单WAN: ' + wanEngList[0]) : '未分配');
		const npuNode = E('div', {}, [
			E('div', {}, [
				npuBadge,
				E('span', {}, npu.reason || '')
			]),
			E('div', { 'style': 'margin-top:3px;font-size:90%;opacity:0.85;' },
				'WAN 微码引擎: ' + wanEngMode +
				(npu.wan_pc ? (' (PC ' + npu.wan_pc + ')') : '') +
				' · 硬件状态: ' + (!npu.ports_readable ? '未知' : npu.fault ? '异常' : npu.prepared ? '就绪' : '初始化中')),
			E('div', { 'style': 'margin-top:2px;font-size:90%;opacity:0.85;' },
				!npu.flows_readable ? '无可用流表统计' :
				'当前表项 ' + npu.active_flows + '（含 PPPoE ' + npu.pppoe_flows + '） · 拒绝的 PPPoE ' + npu.refused +
				' · 有计数器 ' + npu.sampled + ' · 有命中 ' + npu.hits +
				(npu.sampled ? ' · 当前表项合计 ' + npu.hw_packets + ' 包 / ' + formatBytes(npu.hw_bytes) : '') +
				' · TC 规则下发成功 ' + npu.tc_ok + ' / 拒绝 ' + npu.tc_reject)
		]);

		// 5. Software Flow Offload + BBR + RPS
		const swActive = !!sw.ft_active;
		const ratio = sw.total_flows > 0 ? Math.round((sw.offload_flows * 100) / sw.total_flows) : 0;
		const swBadge = swActive
			? badge('已检测到 fw4 流表', '#fff', '#2e9e5b')
			: badge('未检测到 fw4 流表', '#666', 'rgba(128,128,128,0.18)');

		const swNode = E('div', {}, [
			E('div', {}, [
				swBadge,
				E('span', {}, swActive
					? ('带 OFFLOAD 标记的连接: ' + (sw.offload_flows || 0) + ' / ' + (sw.total_flows || 0) + ' (' + ratio + '%) · 活跃流累计流量: ' + formatBytes(sw.offload_bytes))
					: '当前未检测到活动 nft flowtable ft')
			]),
			E('div', { 'style': 'margin-top:3px;font-size:90%;opacity:0.85;' },
				'流表接口: ' + (sw.ft_devices || '无') +
				(sw.wifi_covered ? '（含无线接口）' : '')),
			E('div', { 'style': 'margin-top:2px;font-size:90%;opacity:0.85;' },
				'拥塞算法: ' + (sw.tcp_cca || 'cubic').toUpperCase() +
				' · 队列: ' + (sw.qdisc || 'fq_codel') +
				' · 多核分流: ' + (sw.rps_dualcore ? ('双核 RPS + RFS(' + (sw.rfs_cnt || 0) + ')') : '默认') +
				(sw.openclash_enabled ? (' · OpenClash 共存 (' + (sw.openclash_mode || 'active') + ')') : ''))
		]);

		const rows = [
			['CPU 芯片与温度', cpuNode],
			['无线芯片（Wi-Fi 7）', wifiNode],
			['有线芯片与网口', ethNode],
			['NPU 硬件加速', npuNode],
			['软件流表加速', swNode]
		];

		const table = E('table', { 'class': 'table' });
		for (let i = 0; i < rows.length; i++) {
			table.appendChild(E('tr', { 'class': 'tr' }, [
				E('td', { 'class': 'td left', 'width': '33%' }, [rows[i][0]]),
				E('td', { 'class': 'td left' }, [rows[i][1]])
			]));
		}
		return table;
	}
});
