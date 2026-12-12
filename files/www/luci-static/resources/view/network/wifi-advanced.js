'use strict';
'require view';
'require rpc';
'require uci';
'require ui';

var callStatus = rpc.declare({
	object: 'luci.sr7110-wifi-adv',
	method: 'status'
});

var callApply = rpc.declare({
	object: 'luci.sr7110-wifi-adv',
	method: 'apply'
});

function makeToggle(id, checked, onChange) {
	var input = E('input', {
		'type': 'checkbox',
		'id': id,
		'style': 'position:absolute;opacity:0;width:0;height:0;'
	});
	input.checked = !!checked;

	var knob = E('span', {
		'style': 'position:absolute;top:3px;left:' + (checked ? '25px' : '3px') +
			';width:20px;height:20px;border-radius:50%;background:#fff;' +
			'box-shadow:0 1px 3px rgba(0,0,0,0.28);transition:left .18s ease;'
	});
	var track = E('span', {
		'style': 'position:relative;display:inline-block;width:48px;height:26px;' +
			'border-radius:13px;cursor:pointer;transition:background .18s ease;' +
			'background:' + (checked ? '#2593fc' : '#94a3b8') + ';'
	}, [ input, knob ]);

	function syncStyle() {
		track.style.background = input.checked ? '#2593fc' : '#94a3b8';
		knob.style.left = input.checked ? '25px' : '3px';
	}

	track.addEventListener('click', function() {
		input.checked = !input.checked;
		syncStyle();
		if (onChange)
			onChange(input.checked);
	});

	return { el: track, input: input };
}

return view.extend({
	load: function() {
		return Promise.all([
			uci.load('wireless'),
			callStatus()
		]);
	},

	render: function(results) {
		var status = results[1] || {};
		var radios = status.radios || [];
		var hostapdMap = status.hostapd || {};

		var muEnabled = true;
		var punctEnabled = false;
		var punctThresh = 75;
		var punctBitmap = 0;

		for (var i = 0; i < radios.length; i++) {
			var r = radios[i];
			if (r.he_mu_beamformer === '0' || r.mu_beamformer === '0')
				muEnabled = false;
			if (r.band === '5g') {
				var th = parseInt(r.punct_acs_threshold || '0', 10) || 0;
				var bm = parseInt(r.punct_bitmap || '0', 10) || 0;
				if (th > 0 || bm > 0) {
					punctEnabled = true;
					if (th > 0)
						punctThresh = th;
					if (bm > 0)
						punctBitmap = bm;
				}
			}
		}

		var threshInput = E('input', {
			'type': 'number',
			'min': '1',
			'max': '100',
			'value': String(punctThresh),
			'style': 'width:84px;padding:4px 8px;border-radius:6px;border:1px solid #cbd5e1;'
		});

		var advRow = E('div', {
			'style': 'margin-top:10px;padding:10px 14px;border-radius:8px;' +
				'background:rgba(148,163,184,0.10);display:' + (punctEnabled ? 'flex' : 'none') +
				';align-items:center;gap:12px;flex-wrap:wrap;font-size:13px;'
		}, [
			E('span', { 'style': 'font-weight:500;' }, _('干扰打孔灵敏度阈值 (1~100，默认 75)：')),
			threshInput,
			E('span', { 'style': 'opacity:0.75;font-size:12px;' }, _('数值越低越容易对受干扰的 20MHz 子信道执行打孔（仅 5GHz EHT80/EHT160 生效）'))
		]);

		var muToggle = makeToggle('sr7110_mu_mimo', muEnabled);
		var punctToggle = makeToggle('sr7110_punct', punctEnabled, function(on) {
			advRow.style.display = on ? 'flex' : 'none';
		});

		var infoStyle = 'margin-top:10px;padding:12px 16px;border-radius:8px;' +
			'background:rgba(37,147,252,0.10);border:1px solid rgba(37,147,252,0.35);' +
			'display:flex;align-items:flex-start;gap:10px;line-height:1.6;font-size:13px;';
		var badgeStyle = 'display:inline-flex;align-items:center;justify-content:center;' +
			'width:18px;height:18px;border-radius:50%;background:#2593fc;color:#fff;' +
			'font-size:12px;font-weight:700;flex-shrink:0;margin-top:2px;';

		var btnSubmit = E('button', {
			'class': 'btn cbi-button-action',
			'style': 'min-width:140px;height:38px;border-radius:19px;font-size:14px;font-weight:600;' +
				'background:#2593fc;border-color:#2593fc;color:#fff;cursor:pointer;',
			'click': function() {
				var useMu = muToggle.input.checked ? '1' : '0';
				var usePunct = punctToggle.input.checked;
				var thVal = parseInt(threshInput.value, 10);
				if (isNaN(thVal) || thVal < 1 || thVal > 100)
					thVal = 75;

				var devs = uci.sections('wireless', 'wifi-device');
				for (var j = 0; j < devs.length; j++) {
					var sec = devs[j]['.name'];
					var band = uci.get('wireless', sec, 'band') || '';
					uci.set('wireless', sec, 'mu_beamformer', useMu);
					uci.set('wireless', sec, 'mu_beamformee', useMu);
					uci.set('wireless', sec, 'su_beamformer', useMu);
					uci.set('wireless', sec, 'he_mu_beamformer', useMu);
					uci.set('wireless', sec, 'he_su_beamformer', useMu);
					if (band === '5g') {
						uci.set('wireless', sec, 'eht_mu_beamformer', useMu);
						uci.set('wireless', sec, 'eht_su_beamformer', useMu);
						uci.set('wireless', sec, 'eht_su_beamformee', useMu);
						if (usePunct) {
							uci.set('wireless', sec, 'punct_acs_threshold', String(thVal));
						} else {
							uci.unset('wireless', sec, 'punct_acs_threshold');
							uci.unset('wireless', sec, 'punct_bitmap');
						}
					}
				}

				btnSubmit.disabled = true;
				btnSubmit.textContent = _('正在保存并重载无线…');
				uci.save().then(function() {
					return uci.apply();
				}).then(function() {
					return callApply();
				}).then(function() {
					ui.addNotification(null, E('p', {}, _('Wi-Fi 高级特性已保存，无线正在重新加载（约 5 秒后生效）。')), 'info');
					window.setTimeout(function() {
						window.location.reload();
					}, 3500);
				}).catch(function(err) {
					btnSubmit.disabled = false;
					btnSubmit.textContent = _('提交');
					ui.addNotification(null, E('p', {}, _('保存失败：') + (err && err.message ? err.message : String(err))), 'error');
				});
			}
		}, _('提交'));

		var liveRows = [];
		var phys = Object.keys(hostapdMap).sort();
		for (var k = 0; k < phys.length; k++) {
			var phy = phys[k];
			var h = hostapdMap[phy];
			var bandLabel = (h.hw_mode === 'a') ? '5 GHz' : '2.4 GHz';
			var muOn = (h.he_mu_beamformer === '1' || h.eht_mu_beamformer === '1' || h.vht_mu_beamformer === '1');
			var pTh = parseInt(h.punct_acs_threshold || '0', 10) || 0;
			var pBm = parseInt(h.punct_bitmap || '0', 10) || 0;
			var punctDesc = (h.hw_mode !== 'a')
				? _('2.4 GHz 协议不支持')
				: (pTh > 0 || pBm > 0
					? _('已启用') + ' (threshold=' + pTh + (pBm > 0 ? ', bitmap=0x' + pBm.toString(16) : '') + ')'
					: _('未启用'));
			liveRows.push(E('tr', { 'class': 'tr' }, [
				E('td', { 'class': 'td' }, phy + ' (' + bandLabel + ' · CH ' + (h.channel || '-') + ')'),
				E('td', { 'class': 'td' }, h.ieee80211be === '1' ? 'Wi-Fi 7 (EHT)' : (h.ieee80211ax === '1' ? 'Wi-Fi 6 (HE)' : 'Legacy')),
				E('td', { 'class': 'td', 'style': 'font-weight:600;color:' + (muOn ? '#16a34a' : '#64748b') },
					muOn ? _('已启用') + ' (HE=' + h.he_mu_beamformer + (h.hw_mode === 'a' ? ', EHT=' + h.eht_mu_beamformer : '') + ')' : _('已关闭')),
				E('td', { 'class': 'td', 'style': 'font-weight:600;color:' + ((pTh > 0 || pBm > 0) ? '#16a34a' : '#64748b') }, punctDesc)
			]));
		}

		return E('div', { 'class': 'cbi-map', 'style': 'max-width:860px;' }, [
			E('h2', {}, _('Wi-Fi 高级特性')),
			E('div', { 'class': 'cbi-section', 'style': 'padding:20px 24px;' }, [
				E('div', { 'style': 'display:flex;justify-content:space-between;align-items:center;' }, [
					E('span', { 'style': 'font-size:15px;font-weight:600;' }, 'MU-MIMO'),
					muToggle.el
				]),
				E('div', { 'style': infoStyle }, [
					E('span', { 'style': badgeStyle }, '!'),
					E('span', {}, _('MU-MIMO：“多用户，多输入，多输出”技术，路由器允许多个天线同时发送和接收多个信号（同时控制 VHT / Wi-Fi 6 HE / Wi-Fi 7 EHT MU-MIMO）。'))
				]),

				E('div', { 'style': 'display:flex;justify-content:space-between;align-items:center;margin-top:26px;' }, [
					E('span', { 'style': 'font-size:15px;font-weight:600;' }, 'Preamble Puncturing'),
					punctToggle.el
				]),
				E('div', { 'style': infoStyle }, [
					E('span', { 'style': badgeStyle }, '!'),
					E('span', {}, _('前导码打孔技术，Wi-Fi 7 路由器可以在信道内某些子信道被干扰或阻塞时“打孔”，自动跳过干扰子信道，继续利用未受干扰的部分传输数据，在高干扰环境下仍然提供稳定的高速连接，提高网络传输效率和连接稳定性。'))
				]),
				advRow,

				E('div', { 'style': 'text-align:center;margin-top:26px;' }, [ btnSubmit ])
			]),

			E('div', { 'class': 'cbi-section', 'style': 'margin-top:16px;padding:16px 20px;' }, [
				E('h3', { 'style': 'margin-top:0;' }, _('当前 hostapd 实时生效状态')),
				liveRows.length
					? E('table', { 'class': 'table' }, [
						E('tr', { 'class': 'tr table-titles' }, [
							E('th', { 'class': 'th' }, _('射频 / 频段')),
							E('th', { 'class': 'th' }, _('协议模式')),
							E('th', { 'class': 'th' }, _('MU-MIMO 实时状态')),
							E('th', { 'class': 'th' }, _('Preamble Puncturing 实时状态'))
						])
					].concat(liveRows))
					: E('p', { 'style': 'opacity:0.75;' }, _('未检测到运行中的 hostapd 配置（请确认无线已开启）。'))
			])
		]);
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});
