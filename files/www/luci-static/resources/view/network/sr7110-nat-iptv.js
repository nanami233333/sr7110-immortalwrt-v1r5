'use strict';
'require view';
'require rpc';
'require ui';

var callStatus  = rpc.declare({ object: 'luci.sr7110-extra', method: 'nat_iptv_status' });
var callSetNat  = rpc.declare({ object: 'luci.sr7110-extra', method: 'set_nat', params: ['fullcone'] });
var callSetMc   = rpc.declare({ object: 'luci.sr7110-extra', method: 'set_multicast', params: ['igmp_snooping', 'igmp_proxy', 'mld_proxy'] });
var callSetIptv = rpc.declare({ object: 'luci.sr7110-extra', method: 'set_iptv', params: ['enabled', 'port', 'vlan'] });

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
	load: function() { return callStatus(); },
	render: function(st) {
		st = st || {};
		var natStd = E('input', { 'type': 'radio', 'name': 'sr_nat', 'value': '0' });
		var natFc  = E('input', { 'type': 'radio', 'name': 'sr_nat', 'value': '1' });
		natStd.checked = !st.fullcone;
		natFc.checked  = !!st.fullcone;

		var tgIgmpProxy = mkToggle(st.igmp_proxy);
		var tgIgmpSnoop = mkToggle(st.igmp_snooping);
		var tgMldProxy  = mkToggle(st.mld_proxy);
		var tgIptv      = mkToggle(st.iptv_enabled);

		var curPort = st.iptv_port || 'lan-cpu0';
		var selPort = E('select', { 'class': 'cbi-input-select', 'style': 'max-width:220px;' }, [
			E('option', { 'value': 'lan-cpu0', 'selected': curPort === 'lan-cpu0' ? 'selected' : null }, 'LAN3 (1G 推荐)'),
			E('option', { 'value': 'lan-cpu2', 'selected': curPort === 'lan-cpu2' ? 'selected' : null }, 'LAN2 (1G)'),
			E('option', { 'value': 'eth0',     'selected': curPort === 'eth0'     ? 'selected' : null }, 'LAN1 (2.5G)')
		]);
		var inpVlan = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': st.iptv_vlan || '', 'placeholder': '填写运营商 VLAN ID（1–4094）', 'style': 'max-width:220px;' });

		var btnStyle = 'min-width:130px;height:36px;border-radius:18px;background:#2593fc;border-color:#2593fc;color:#fff;font-weight:600;cursor:pointer;';

		return E('div', { 'class': 'cbi-map', 'style': 'max-width:860px;' }, [
			E('h2', {}, _('NAT 类型、组播与 IPTV 配置')),

			E('div', { 'class': 'cbi-section', 'style': 'padding:20px 24px;' }, [
				E('h3', { 'style': 'margin-top:0;' }, _('NAT 类型配置')),
				E('div', { 'style': 'display:flex;align-items:center;gap:28px;margin:14px 0;' }, [
					E('span', { 'style': 'font-weight:600;' }, _('NAT 类型：')),
					E('label', { 'style': 'display:inline-flex;align-items:center;gap:6px;cursor:pointer;' }, [natStd, _('端口受限 NAT (默认)')]),
					E('label', { 'style': 'display:inline-flex;align-items:center;gap:6px;cursor:pointer;' }, [natFc,  _('全锥型 NAT (FullCone / NAT1)')])
				]),
				E('p', { 'style': 'font-size:12px;opacity:.8;' }, _('nft_fullcone 内核模块状态：') + (st.fullcone_mod ? '✅ 已加载 (NAT1 就绪)' : 'ℹ️ 开启后自动加载')),
				E('div', { 'style': 'text-align:center;margin-top:12px;' }, [
					E('button', { 'class': 'btn', 'style': btnStyle, 'click': function() {
						applyResult(callSetNat(natFc.checked), function() {
							ui.addNotification(null, E('p', {}, _('NAT 类型已保存并重载防火墙。')), 'info');
							setTimeout(function() { location.reload(); }, 1500);
						});
					} }, _('提交'))
				])
			]),

			E('div', { 'class': 'cbi-section', 'style': 'padding:20px 24px;margin-top:16px;' }, [
				E('h3', { 'style': 'margin-top:0;' }, _('组播（IPv4 IGMP / IPv6 MLD）')),
				E('div', { 'style': 'display:flex;justify-content:space-between;align-items:center;padding:8px 0;' }, [E('span', {}, _('IPv4 IGMP 代理 (igmpproxy)')), tgIgmpProxy.el]),
				E('div', { 'style': 'display:flex;justify-content:space-between;align-items:center;padding:8px 0;' }, [E('span', {}, _('IPv4 / IPv6 组播侦听 (IGMP / MLD Snooping)')), tgIgmpSnoop.el]),
				E('div', { 'style': 'display:flex;justify-content:space-between;align-items:center;padding:8px 0;' }, [E('span', {}, _('IPv6 MLD 代理 (omcproxy)')), tgMldProxy.el]),
				E('div', { 'style': 'text-align:center;margin-top:14px;' }, [
					E('button', { 'class': 'btn', 'style': btnStyle, 'click': function() {
						applyResult(callSetMc(tgIgmpSnoop.input.checked, tgIgmpProxy.input.checked, tgMldProxy.input.checked), function() {
							ui.addNotification(null, E('p', {}, _('组播配置已应用。')), 'info');
							setTimeout(function() { location.reload(); }, 1200);
						});
					} }, _('提交'))
				])
			]),

			E('div', { 'class': 'cbi-section', 'style': 'padding:20px 24px;margin-top:16px;' }, [
				E('h3', { 'style': 'margin-top:0;' }, _('IPTV 专线桥接')),
				E('div', { 'style': 'display:flex;justify-content:space-between;align-items:center;padding:8px 0;' }, [E('span', {}, _('开启 IPTV 专线口')), tgIptv.el]),
				E('div', { 'style': 'display:flex;align-items:center;gap:14px;padding:8px 0;flex-wrap:wrap;' }, [
					E('span', {}, _('指定 IPTV 物理网口：')), selPort,
					E('span', {}, _('IPTV VLAN ID（启用时必填）：')), inpVlan
				]),
				E('div', { 'style': 'text-align:center;margin-top:14px;' }, [
					E('button', { 'class': 'btn', 'style': btnStyle, 'click': function() {
						applyResult(callSetIptv(tgIptv.input.checked, selPort.value, inpVlan.value), function() {
							ui.addNotification(null, E('p', {}, _('IPTV 配置已保存，网络已重载。')), 'info');
							setTimeout(function() { location.reload(); }, 2500);
						});
					} }, _('提交'))
				])
			])
		]);
	},
	handleSaveApply: null, handleSave: null, handleReset: null
});
