# pxs1ud-sdr

PLEX **PX-S1UD**（Siano SMS2270 RIO）を広帯域 SDR として使うためのツール群です。基本波の選局範囲は **32.05–1,255.5 MHz**。8 bit I/Q は `raw20` で最大 **20 Msps**、ADC の 12 bit を保持する `full12` は公称 **12 Msps** で取得できます。

- 生 I/Q の記録、`rtl_tcp` / SoapySDR 配信、Web スペクトラム表示、音声復調、実波スキャンに対応します。
- CATV の ISDB-C（64-QAM / TSMF）を MPEG-2 TS に復調できます。ADS-B 受信には SoapySDR 経由で `dump1090-fa` を使えます。
- `raw20` は中心周波数の前後 10 MHz を一度に取り込みます。最大 LPF 設定で実測した −3 dB 全幅は **10.98 MHz** です。[帯域端の測定条件](docs/hardware-limits.md#raw20-の瞬時帯域と周波数応答)

## 対応ハードウェア

| モデル | USB ID | 状態 |
|---|---|---|
| **PLEX PX-S1UD**（Siano SMS2270 RIO） | `3275:0080` | 実機検証済み |
| **VASTDTV VT20** / **MyGica S270** | `3275:0080` | 実機未検証（同等・OEM 品、別 USB ID ロットは未対応） |

## インストール

- **必須**: Meson 1.3+、Ninja、C11 コンパイラ、Python 3.10+
- **USB 受信**には `pkg-config`、`libusb-1.0`、別途用意した純正ファームウェア `/lib/firmware/isdbt_rio.inp`（`SMS-ISDBT 07.03.09 RIO`）を使います。受信サーバーは起動時に RAM 用オーバーレイを合成してロードします。
- **SoapySDR（任意）**: C++17 コンパイラ、SoapySDR 0.8+
- **Web 表示・変換・スキャン（任意）**: NumPy（`meson test` 時は SciPy も必要）

```sh
meson setup build --prefix /usr/local
meson compile -C build
meson test -C build
meson install -C build
```

インストールせずに試す場合は各コマンドの前に `meson devenv -C build` を付けます。ビルドオプションは [docs/reference.md](docs/reference.md#ビルドオプションmesonoptions) を参照してください。

---

## 受信サーバーの起動（共通）

`pxs1ud-specan` / `pxs1ud-scan` / `pxs1ud-isdbc` / SoapySDR / SDR++ などは、常駐サーバー `pxs1ud-rtl-tcp` 経由でチューナを共有します（起動時にパッチを自動ロード、複数接続時は**後勝ち排他**）。

```sh
pxs1ud-rtl-tcp \
  --host 127.0.0.1 \
  --rtl-tcp-port 1234 \
  --iq-port 1235 \
  --iq-unix /run/pxs1ud/pxs1ud-iq.sock
```

<sub>個人ユーザーで動かす場合は `--iq-unix /run/user/1000/pxs1ud-iq.sock` 等を指定してください。`--endpoint auto` は `$XDG_RUNTIME_DIR/pxs1ud-iq.sock` → `/run/pxs1ud/pxs1ud-iq.sock` → `/run/user/<uid>/pxs1ud-iq.sock` → `localhost:1235` の順に探します。</sub>

---

## CLI の基本的な使い方

| コマンド | 主な用途 |
|---|---|
| `pxs1ud-iq` | 単発の FW ロード・I/Q 録音・変換・標準出力配信（サーバー不要） |
| `pxs1ud-rtl-tcp` | `rtl_tcp`（`:1234`）＆ ネイティブ I/Q（`:1235` / Unix ソケット）配信 |
| `pxs1ud-specan` | ブラウザ動作のスペクトラムアナライザ＆音声復調（`:8074`） |
| `pxs1ud-scan` | 偽像・スプリアスを除外した実波スキャン CLI |
| `pxs1ud-isdbc` | CATV ISDB-C（64-QAM / TSMF）復調 → 188 B MPEG-2 TS 出力 |

### 生 I/Q の記録・配信（`pxs1ud-iq`）

USB デバイスを直接使うコマンドです。受信サーバーが動いている場合は、記録前に停止し、終了後に再開します。

```sh
pxs1ud-iq load                                                  # パッチをロード
pxs1ud-iq capture 482142857 iq_out --profile raw20 --lpf 7 --seconds 5
pxs1ud-iq decode iq_out iq_out.npz                              # complex64 NPZ へ変換
pxs1ud-iq stream 435000000 --profile raw12 > stream.iq          # 標準出力へ連続配信
pxs1ud-iq harmonic 1503400000 iq1503-h3 --order 3 --seconds 2   # 奇数次高調波（VHF/UHF LO）を SigMF 保存
```

### Web スペクトラムアナライザ（`pxs1ud-specan`）

```sh
# ローカル接続（ブラウザで http://127.0.0.1:8074/ を開く）
pxs1ud-specan --receiver /run/pxs1ud/pxs1ud-iq.sock

# リモートの pxs1ud-rtl-tcp へ SSH ポートフォワード経由で接続
ssh -NT -o ExitOnForwardFailure=yes -L 1235:127.0.0.1:1235 "$receiver_host"
pxs1ud-specan --receiver 127.0.0.1:1235
```

### 実波スキャン（`pxs1ud-scan`）

```sh
pxs1ud-scan 76M 108M                          # 通常スキャン（デュアル LO で偽像除外）
pxs1ud-scan 40M 960M --json scan.json         # JSON 出力
pxs1ud-scan 118M 137M --entropy --dwell 3.0   # 時間エントロピーで微弱波・バースト探索
```

### SDR アプリ（SDR++ / GQRX / SoapySDR）

- **`rtl_tcp`** は `127.0.0.1:1234` に接続します。サンプルレートを `20000000` Hz に設定すると、`raw20` の符号なし 8 bit I/Q を受信できます。
- **SoapySDR** は `driver=pxs1ud` を指定します。20 Msps には `profile=raw20`、12 bit 取得には `profile=full12` などを選べます。

```sh
SoapySDRUtil --find="driver=pxs1ud"
SoapySDRUtil --probe="driver=pxs1ud,endpoint=localhost:1235,profile=raw20"
```

<sub>独自 prefix へインストールした場合はモジュールディレクトリを `SOAPY_SDR_PLUGIN_PATH` に追加してください。90 MHz 倍数付近（例: `91.8 MHz`）は `profile=raw14` を推奨します。</sub>

### CATV ISDB-C 単体復調（`pxs1ud-isdbc`）

```sh
pxs1ud-isdbc --endpoint auto --channel 435:0x1234 --b25 --seconds 10 --stats > output.ts
```

- `--channel <MHz|Hz|Cnn>[:<tsid>]`: 周波数と TSMF TSID を指定
- `--b25`: B-CAS カード（`pcscd` + `libaribb25.so.0`）でプロセス内復号
- `--profile` の既定は `raw12` です。[選択できる ISDB-C 入力プロファイル](docs/reference.md#pxs1ud-isdbc)

<sub>ゲイン（`--lna` / `--mixer` / `--pga`）・アナログ LPF（`--lpf`）・全プロファイル・SoapySDR スケール・ネイティブ JSON プロトコルは [docs/reference.md](docs/reference.md) を参照してください。</sub>

---

## mirakc / Mirakurun との連携（CATV ISDB-C）

あらかじめホスト側で `pxs1ud-rtl-tcp` を起動しておきます。なお SDR クライアントから接続すると、進行中の録画は後勝ちで中断されます。

### mirakc

同梱の [mirakc/mirakc-bs-config.yml](mirakc/mirakc-bs-config.yml) とラッパー `pxs1ud-isdbc-bs`（`--endpoint auto --b25` を既定付与）を使います。周波数と TSID（`'423:0x1234'`）は利用する CATV 局の編成へ置き換えてください。

```yaml
channels:
  - name: Cable BS
    type: BS
    channel: '423:0x1234'

tuners:
  - name: PX-S1UD ISDB-C
    types: [BS]
    command: >-
      /opt/bin/pxs1ud-isdbc-bs --channel {{{channel}}}
    decoded: true
```

**コンテナ利用時**: `/run/pcscd`、I/Q 用 Unix ソケットのディレクトリ、ホスト共有ライブラリ（`/opt/recisdb-host`）をコンテナへマウントし、`pxs1ud-isdbc` と `pxs1ud-isdbc-bs` を `/opt/bin/` 等へ配置します。ホスト直接実行の場合は `command` に `pxs1ud-isdbc --endpoint auto --b25 --channel {{{channel}}}` をそのまま指定できます。

### Mirakurun

`pxs1ud-isdbc` は標準出力へ 188 バイト MPEG-2 TS を連続出力するため、Mirakurun のチューナコマンドからも呼び出せます（※以下は設定例であり、Mirakurun 本体での動作は未検証です）。

`tuners.yml`（`--b25` で復号する場合。Mirakurun 側の `decoder` を使う場合は `--b25` を外して `decoder: arib-b25-stream-test` を追加）:

```yaml
- name: PX-S1UD-ISDB-C
  types:
    - BS
  command: /usr/local/bin/pxs1ud-isdbc --endpoint auto --channel <channel> --b25
  isDisabled: false
```

`channels.yml`:

```yaml
- name: Cable BS
  type: BS
  channel: '423:0x1234'
```

---

## dump1090 との連携（ADS-B / Mode S）

### 方法 1: `dump1090-fa` + SoapySDR 直結（推奨）

`SOAPYSDR=yes` でビルドした上流 `flightaware/dump1090`（実行ファイル名 `dump1090`）から `driver=pxs1ud` で直接 **2.4 Msps `CS16`** を受信できます。既定（`profile=auto`）では `full2p4`（PLL2 直接分周 `2.4 Msps`・12 bit 可逆 `XOR24`・約 **7.2 MB/s**、クライアント側 FIR なし）が選ばれるため、ローカル Unix ソケットだけでなく LAN 経由でも低負荷で動作します。

```sh
# 既定（full2p4 / 2.4 Msps 12 bit 直接取得、手動ゲイン最大 41.5 dB）
dump1090 --device-type soapy \
  --device "driver=pxs1ud,endpoint=/run/pxs1ud/pxs1ud-iq.sock" \
  --bandwidth 5000000 --quiet --stats

# AGC を使う場合
dump1090 --device-type soapy \
  --device "driver=pxs1ud,endpoint=/run/pxs1ud/pxs1ud-iq.sock" \
  --bandwidth 5000000 --enable-agc --quiet --stats
```

<sub>※ 一部ディストリビューションのパッケージ版 `dump1090` は `SOAPYSDR` 無効でビルドされています。その場合は上流ソースを `SOAPYSDR=yes` でビルドするか、下の方法 2 を使用してください。</sub>

### 方法 2: SoapySDR 無効の `dump1090`（`rtl_tcp` ポートからパイプ入力）

`pxs1ud-rtl-tcp` の `:1234`（`full2p4` 直接取得を `2.4 Msps UC8` へ変換、約 4.8 MB/s）を `dump1090 --ifile - --iformat UC8` へ渡します。

```sh
python3 -c '
import socket, struct, sys
s = socket.create_connection(("127.0.0.1", 1234))
s.recv(12, socket.MSG_WAITALL)  # RTL0 ヘッダを読み捨て
s.sendall(struct.pack(">BI", 2, 2_400_000) + struct.pack(">BI", 1, 1_090_000_000) + struct.pack(">BI", 3, 0))
out = sys.stdout.buffer
while (buf := s.recv(65536)):
    out.write(buf)
' | dump1090 --ifile - --iformat UC8 --quiet --stats
```

---

## 詳細ドキュメント

- [docs/reference.md](docs/reference.md) — ビルドオプション・I/Q プロファイル・ゲイン / LPF・各ツール詳細・SoapySDR 仕様・ネイティブ JSON プロトコル
- [docs/hardware-spec.md](docs/hardware-spec.md) — SoC・RF・USB・メモリマップ・確定済みレジスタ仕様書
- [docs/hardware-limits.md](docs/hardware-limits.md) — サンプルレート上限・USB 2.0 実効帯域・ARC700 処理時間・RF/IF 特性・受信確認済み周波数

## ライセンス

ソースコードは [Apache-2.0](LICENSE-APACHE) または [MIT](LICENSE-MIT) のデュアルライセンスです。

USB 受信ライブラリは `libusb-1.0`（LGPL-2.1-or-later）へ動的リンクし、`pxs1ud-isdbc` は `--b25` 指定時のみ `dlopen("libaribb25.so.0")` を呼び出します。各外部ライブラリにはそれぞれのライセンスが適用されます。

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
