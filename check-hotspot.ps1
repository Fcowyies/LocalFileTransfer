# 手机热点互访诊断：连上热点后运行
# 用法: powershell -ExecutionPolicy Bypass -File check-hotspot.ps1

try { [Console]::OutputEncoding = [System.Text.Encoding]::GetEncoding(936) } catch {}

function Title($t) { Write-Host ""; Write-Host ("=" * 12 + " " + $t + " " + "=" * 12) -ForegroundColor Cyan }

Title "本机所有 IPv4 地址"
$cfg = ipconfig /all | Out-String
$blocks = $cfg -split "`r`n`r`n"
foreach ($b in $blocks) {
    if ($b -match 'IPv4') {
        $lines = $b -split "`r`n" | Where-Object { $_ -match '\S' }
        $ip = ($b | Select-String -Pattern 'IPv4.*?:\s*([\d\.]+)' -AllMatches).Matches.Groups[1].Value
        $desc = ($b | Select-String -Pattern 'Description|描述').Line
        Write-Host ("  {0,-16} {1}" -f ($ip -join ','), $desc.Trim())
    }
}

Title "默认路由（看谁的 Metric 最小）"
route print -4 | Select-String -Pattern '0\.0\.0\.0' | ForEach-Object { Write-Host $_.Line }

Title "热点网段路由是否存在"
$hotspotIps = [regex]::Matches($cfg, '192\.168\.\d+\.\d+|172\.20\.10\.\d+|10\.42\.0\.\d+') | ForEach-Object { $_.Value } | Sort-Object -Unique
if ($hotspotIps) {
    Write-Host "  发现疑似热点网段 IP: $($hotspotIps -join ', ')"
    $routeTable = route print -4 | Out-String
    foreach ($ip in $hotspotIps) {
        $net = ($ip -split '\.')[0..2] -join '.'
        $hit = $routeTable -split "`r`n" | Where-Object { $_ -match [regex]::Escape($net + '.') }
        if ($hit) {
            Write-Host "  [$net.x] 相关路由:" -ForegroundColor Green
            $hit | ForEach-Object { Write-Host "    $($_.Trim())" }
        } else {
            Write-Host "  [$net.x] 路由表中找不到！流量可能被默认路由/VPN 接管" -ForegroundColor Yellow
        }
    }
} else {
    Write-Host "  未发现热点网段地址 —— 电脑可能没连上热点" -ForegroundColor Yellow
}

Title "Ping 网关（手机）"
$gateways = [regex]::Matches($cfg, 'Default Gateway.*?:\s*(\d+\.\d+\.\d+\.\d+)') | ForEach-Object { $_.Groups[1].Value } | Sort-Object -Unique
if ($gateways) {
    foreach ($g in $gateways) {
        $r = Test-Connection -ComputerName $g -Count 2 -Quiet -ErrorAction SilentlyContinue
        if ($r) { Write-Host "  $g  可达 ✓" -ForegroundColor Green }
        else { Write-Host "  $g  不通 ✗" -ForegroundColor Red }
    }
} else { Write-Host "  没有 IPv4 默认网关" -ForegroundColor Yellow }

Title "防火墙状态"
$fw = netsh advfirewall show allprofiles state 2>&1 | Out-String
if ($fw -match '拒绝访问|Access is denied') { Write-Host "  需要管理员权限才能读取，跳过" -ForegroundColor Yellow }
else { $fw -split "`r`n" | Where-Object { $_ -match '\S' -and $_ -match 'Profile|配置文件|State|状态|开|关|ON|OFF' } | ForEach-Object { Write-Host "  $($_.Trim())" } }

Title "结论提示"
Write-Host @"
  · 若「热点网段路由」里没有 192.168.x.x 的条目，或它指向 VPN 虚拟网卡
    → 加静态路由（管理员 PowerShell，把 <手机IP> 换成 ping 通的那个网关）：
        route add 192.168.43.0 mask 255.255.255.0 <手机IP> metric 1
  · 若能看到路由但 ping 网关不通
    → 手机热点开启了「客户端隔离」，换下面 Tailscale 方案
  · 若都正常
    → 直接跑 fileshare.py，手机浏览器访问电脑 IP 即可传文件
"@ -ForegroundColor Gray
