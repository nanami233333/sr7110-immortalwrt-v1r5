'use strict';
'require view';
'require rpc';
'require ui';

var callSpdStatus = rpc.declare({ object: 'luci.sr7110-extra', method: 'speedtest_status' });
var callSetHb     = rpc.declare({ object: 'luci.sr7110-extra', method: 'set_homebox', params: ['enabled', 'port'] });
var callSetIperf  = rpc.declare({ object: 'luci.sr7110-extra', method: 'set_iperf3', params: ['enabled'] });
var callRunWan    = rpc.declare({ object: 'luci.sr7110-extra', method: 'run_wan_speedtest' });

function applyResult(promise, success) {
	return promise.then(function(result) {
		if (!result || result.ok !== true)
			throw new Error(result && result.error || _('操作未成功，请查看系统日志。'));
		return success(result);
	}).catch(function(error) {
		ui.addNotification(null, E('p', {}, error.message || String(error)), 'error');
	});
}

function mkToggle(checked) {
	var inp = E('input', { 'type': 'checkbox', 'style': 'position:absolute;opacity:0;width:0;height:0;' });
	inp.checked = !!checked;
	var knob = E('span', { 'style': 'position:absolute;top:3px;left:' + (checked ? '25px' : '3px') + ';width:20px;height:20px;border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.28);transition:left .18s;' });
	var trk = E('span', { 'style': 'position:relative;display:inline-block;width:48px;height:26px;border-radius:13px;cursor:pointer;background:' + (checked ? '#2593fc' : '#94a3b8') + ';transition:background .18s;' }, [inp, knob]);
	trk.addEventListener('click', function() {
		inp.checked = !inp.checked;
		trk.style.background = inp.checked ? '#2593fc' : '#94a3b8';
		knob.style.left = inp.checked ? '25px' : '3px';
	});
	return { el: trk, input: inp };
}

return view.extend({
	load: function() { return callSpdStatus(); },
	render: function(st) {
		st = st || {};
		var tgHb = mkToggle(st.homebox_running);
		var tgIp = mkToggle(st.iperf3_running);
		var port = st.homebox_port || '3300';
		var host = window.location.hostname || st.lan_ip || '192.168.5.1';
		var hbUrl = 'http://' + host + ':' + port + '/';
		var logPre = E('pre', { 'style': 'background:#0f172a;color:#e2e8f0;padding:14px;border-radius:8px;min-height:110px;max-height:320px;overflow:auto;font-size:12px;' },
			st.wan_log || _('点击下方「开始外网满速测速」直接从路由器 2.5G WAN 口测试真实外网上下行速率。'));
		var btnStyle = 'min-width:140px;height:36px;border-radius:18px;background:#2593fc;border-color:#2593fc;color:#fff;font-weight:600;cursor:pointer;';

		return E('div', { 'class': 'cbi-map', 'style': 'max-width:880px;' }, [
			E('h2', {}, _('满速测速（Homebox 局域网 + 全球网测外网 + iperf3）')),

			E('div', { 'class': 'cbi-section', 'style': 'padding:18px 22px;' }, [
				E('h3', { 'style': 'margin-top:0;' }, _('① 局域网满速测速（Homebox Web 测速，跑满 Wi-Fi 7 / 2.5G）')),
				E('div', { 'style': 'display:flex;justify-content:space-between;align-items:center;padding:8px 0;' }, [
					E('span', {}, _('开启 Homebox 服务（端口 ' + port + '）')), tgHb.el
				]),
				E('div', { 'style': 'display:flex;gap:12px;margin-top:12px;flex-wrap:wrap;' }, [
					E('button', { 'class': 'btn', 'style': btnStyle, 'click': function() {
						applyResult(callSetHb(tgHb.input.checked, port), function() {
							ui.addNotification(null, E('p', {}, _('Homebox 状态已更新。')), 'info');
							setTimeout(function() { location.reload(); }, 1000);
						});
					} }, _('保存开关')),
					E('a', { 'class': 'btn cbi-button-positive', 'href': hbUrl, 'target': '_blank', 'style': 'line-height:34px;border-radius:18px;padding:0 18px;' }, _('打开 Homebox 局域网测速页 ↗'))
				])
			]),

			E('div', { 'class': 'cbi-section', 'style': 'padding:18px 22px;margin-top:16px;' }, [
				E('h3', { 'style': 'margin-top:0;' }, _('② 外网宽带满速测速（中国信通院 · 全球网测，自动选择本省最近节点）')),
				logPre,
				E('div', { 'style': 'display:flex;gap:12px;margin-top:10px;' }, [
					E('button', { 'class': 'btn', 'style': btnStyle, 'click': function() {
						logPre.textContent = _('正在启动全球网测，每 1 秒自动刷新实时速率…');
						applyResult(callRunWan(), function() {
							var timer = setInterval(function() {
								callSpdStatus().then(function(cur) {
									if (cur && cur.wan_log) logPre.textContent = cur.wan_log;
									if (cur && !cur.wan_busy && cur.wan_log && cur.wan_log.indexOf('测速完成') >= 0)
										clearInterval(timer);
								});
							}, 1000);
						});
					} }, _('开始全球网测'))
				])
			]),

			E('div', { 'class': 'cbi-section', 'style': 'padding:18px 22px;margin-top:16px;' }, [
				E('h3', { 'style': 'margin-top:0;' }, _('③ iperf3 专业测速服务端')),
				E('div', { 'style': 'display:flex;justify-content:space-between;align-items:center;padding:8px 0;' }, [
					E('span', {}, _('开启 iperf3 -s（客户端运行：iperf3 -c ' + host + ' -P 4）')), tgIp.el
				]),
				E('div', { 'style': 'margin-top:10px;' }, [
					E('button', { 'class': 'btn', 'style': btnStyle, 'click': function() {
						applyResult(callSetIperf(tgIp.input.checked), function() {
							ui.addNotification(null, E('p', {}, _('iperf3 服务端状态已更新。')), 'info');
							setTimeout(function() { location.reload(); }, 800);
						});
					} }, _('保存开关'))
				])
			])
		]);
	},
	handleSaveApply: null, handleSave: null, handleReset: null
});
