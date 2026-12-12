local m = Map("turboacc", "Turbo ACC 网络加速", "软件 Flow Offload / ZTE ZX279133 NPU 硬件加速 / BBR。本机型尚未完成 NPU 验收，默认关闭硬件卸载。启用 QoS、SQM 或设备限速前应关闭流量卸载。BBR 只影响路由器自身 TCP。")
local s = m:section(NamedSection, "config", "turboacc")
s.anonymous = true
s.addremove = false

local e = s:option(Flag, "enabled", "应用本页设置")
e.default = "1"
e.rmempty = false

local sw = s:option(Flag, "sw_flow", "软件 Flow Offload")
sw.default = "1"
sw.rmempty = false

local hw = s:option(Flag, "hw_flow", "ZTE NPU 硬件加速 (Hardware Flow Offload)")
hw.description = "实验功能。启用代理、限速或多 WAN 策略时，实际卸载状态受防火墙保护规则限制。"
hw:depends("sw_flow", "1")
hw.default = "0"
hw.rmempty = false

local bbr = s:option(Flag, "bbr_cca", "BBR TCP 拥塞控制")
bbr.default = "0"
bbr.rmempty = false

return m
