package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"flag"
	"fmt"
	"os"
	"sort"
	"strings"
	"sync"
	"time"
)

func genIMEI() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return "86" + hex.EncodeToString(b)[:13]
}

func runTransfer(s Server, uuid string, upload bool, threads int, dur time.Duration) float64 {
	ctx, cancel := context.WithTimeout(context.Background(), dur)
	defer cancel()
	var counter byteCounter
	var wg sync.WaitGroup
	for i := 0; i < threads; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if upload {
				uploadWorker(ctx, s, uuid, &counter)
			} else {
				downloadWorker(ctx, s, uuid, &counter)
			}
		}()
	}

	var samples []float64
	prev := int64(0)
	tPrev := time.Now()
	ticker := time.NewTicker(1 * time.Second)
	defer ticker.Stop()
	sec := 0
	for {
		select {
		case <-ctx.Done():
			wg.Wait()
			if len(samples) == 0 {
				return 0
			}
			return avgTop3(samples)
		case now := <-ticker.C:
			sec++
			cur := counter.snap()
			delta := cur - prev
			dt := float64(now.Sub(tPrev).Milliseconds())
			prev = cur
			tPrev = now
			mbps := calcMbps(delta, dt)
			if sec >= 2 && mbps > 0.01 {
				samples = append(samples, mbps)
			}
			dir := "下载"
			if upload {
				dir = "上传"
			}
			fmt.Printf("  [%s %2ds] 实时速率: %7.2f Mbps\n", dir, sec, mbps)
		}
	}
}

func main() {
	threads := flag.Int("t", 8, "concurrent threads")
	durSec := flag.Int("d", 8, "test duration seconds")
	ipv6 := flag.Bool("6", false, "use IPv6 nodes")
	flag.Parse()

	fmt.Println("=== 中国信通院 · 全球网测 (路由器本地满速直测) ===")
	fmt.Println("[1/4] 正在识别当前宽带出口地区与运营商...")
	base, info, err := fetchClient()
	if err != nil {
		fmt.Printf("错误: 无法连接全球网测调度服务器: %v\n", err)
		os.Exit(1)
	}
	prov := strings.TrimSpace(info.Province)
	city := strings.TrimSpace(info.City)
	oper := strings.TrimSpace(info.Oper)
	if prov == "" {
		prov = "北京"
	}
	if city == "" {
		city = prov
	}
	if oper == "" {
		oper = "电信"
	}
	fmt.Printf("  出口 IP : %s\n", info.IP)
	fmt.Printf("  归属地区: %s %s · %s\n", prov, city, oper)

	fmt.Println("[2/4] 正在自动匹配附近延迟最低的全球网测服务器...")
	servers, err := matchServers(base, info.IP, prov, city, oper, *ipv6)
	if err != nil || len(servers) == 0 {
		// Fallback to major city if province match returns empty
		servers, err = matchServers(base, info.IP, prov, prov, oper, *ipv6)
	}
	if err != nil || len(servers) == 0 {
		fmt.Printf("错误: 未获取到可用测速节点 (%v)\n", err)
		os.Exit(1)
	}

	type cand struct {
		srv Server
		rtt float64
	}
	limit := len(servers)
	if limit > 6 {
		limit = 6
	}
	var cands []cand
	var mu sync.Mutex
	var wg sync.WaitGroup
	for i := 0; i < limit; i++ {
		wg.Add(1)
		go func(s Server) {
			defer wg.Done()
			if !tcpOK(s.HostIP, s.Port) {
				return
			}
			rtt := measureLatency(s.HostIP, s.Port)
			if rtt > 0 {
				mu.Lock()
				cands = append(cands, cand{srv: s, rtt: rtt})
				mu.Unlock()
			}
		}(servers[i])
	}
	wg.Wait()

	if len(cands) == 0 {
		fmt.Println("错误: 附近测速节点均无法连接，请检查外网状态。")
		os.Exit(1)
	}
	sort.Slice(cands, func(i, j int) bool { return cands[i].rtt < cands[j].rtt })

	imei := genIMEI()
	var chosen cand
	var uuid string
	for _, c := range cands {
		u, e := enqueue(c.srv, imei, 1000)
		if e == nil && u != "" {
			chosen = c
			uuid = u
			break
		}
		fmt.Printf("  跳过繁忙节点 %s (%v)\n", c.srv.HostName, e)
	}
	if uuid == "" {
		fmt.Println("错误: 所有就近测速节点当前繁忙，请稍后重试。")
		os.Exit(1)
	}

	fmt.Printf("  已选节点: %s (%s:%d)\n", chosen.srv.HostName, chosen.srv.HostIP, chosen.srv.Port)
	fmt.Printf("  节点延迟: %.1f ms\n", chosen.rtt)

	dur := time.Duration(*durSec) * time.Second
	fmt.Printf("[3/4] 正在测试多线程下载 (%d 线程, %d 秒)...\n", *threads, *durSec)
	downMbps := runTransfer(chosen.srv, uuid, false, *threads, dur)

	// Re-enqueue for upload if needed (reuse same uuid, fallback to fresh enqueue)
	fmt.Printf("[4/4] 正在测试多线程上传 (%d 线程, %d 秒)...\n", *threads, *durSec)
	upMbps := runTransfer(chosen.srv, uuid, true, *threads, dur)

	fmt.Println("------------------------------------------------")
	fmt.Printf("测速节点: %s\n", chosen.srv.HostName)
	fmt.Printf("网络延迟: %.1f ms\n", chosen.rtt)
	fmt.Printf("下行速率: %.2f Mbps  (%.2f MB/s)\n", downMbps, downMbps/8.0)
	fmt.Printf("上行速率: %.2f Mbps  (%.2f MB/s)\n", upMbps, upMbps/8.0)
	fmt.Println("------------------------------------------------")
}
