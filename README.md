# pxs1ud-sdr

PLEX **PX-S1UD**（Siano SMS2270 RIO）を広帯域 SDR 受信機として利用するための I/Q キャプチャ・配信ツール群と、CATV 向け **ISDB-C（J.83 Annex C / 64-QAM）** 復調器の実装です。

- **選局可能周波数**: **32.05–1,255.5 MHz**（基本波の実測確認: 76.5 MHz FM 〜 1,090 MHz Mode S、局発の高調波混合で 2,402 / 2,426 MHz の BLE 広告を復元確認 → [測定条件と詳細](docs/hardware-limits.md#5-rf-フロントエンド周波数範囲ゲインif-特性)）
- **最大サンプルレート**: **19.47 Msps（8 bit）** / **12.0 Msps（12 bit 可逆 `XOR24`）**
- **アナログ制御**: LNA（`1..5`）・Mixer（`1..7`）・PGA（`6..89`）の独立固定、広帯域（`1.8–11.4 MHz`）／単局狭帯域（`282–486 kHz`）アナログ LPF 切替

> [!NOTE]
> リポジトリには純正ファームウェアやビルド済みバイナリを含めていません。ビルド時にソースからアセンブルした RAM パッチ（`ISDB-IQ20`）を、実行環境の `/lib/firmware/isdbt_rio.inp`（`SMS-ISDBT 07.03.09 RIO`）へメモリ上で合成してチューナの SRAM にロードします。

## 対応ハードウェア

| モデル | チップセット / USB ID | 状態 |
|---|---|---|
| **PLEX PX-S1UD** | Siano SMS2270 RIO / `3275:0080` | 実機検証済み |
| **VASTDTV VT20** / **MyGica S270** | SMS2270 搭載の同等・OEM 互換ドングル | 実機未検証（`3275:0080` ロット対象） |

※ 現行の USB 検出処理は ID `3275:0080` のみを対象としています。同じ互換モデル名でも USB ID が異なるロットはそのままでは認識されません。

## 収録ツール

| コマンド | 用途 | 主な接続先・出力 |
|---|---|---|
| [`pxs1ud-iq`](#生-iq-の取得pxs1ud-iq) | FW ロード、I/Q 録音・変換・配信、高調波記録 | ファイル / stdout / SigMF |
| [`pxs1ud-rtl-tcp`](#ネットワーク配信pxs1ud-rtl-tcp) | SDR++・GQRX 向け `rtl_tcp` ＆ ネイティブ I/Q サーバー | `:1234` / `:1235` / Unix ソケット |
| [`pxs1ud-specan`](#web-スペクトラムアナライザpxs1ud-specan) | ブラウザ動作のスペクトラムアナライザ＆音声復調 | `http://127.0.0.1:8074/` |
| [`pxs1ud-scan`](#実波スキャナpxs1ud-scan) | デュアル LO 実波掃引＆エントロピースキャン CLI | 端末一覧 / JSON |
| [`pxs1ud-isdbc`](#isdb-c-復調と-mirakc-連携pxs1ud-isdbc) | CATV ISDB-C（64-QAM / TSMF）復調・`mirakc` 連携 | MPEG-2 TS（stdout） |

---

## ビルドとインストール

### 必要環境

- **必須**: Meson 1.3+、Ninja、C11 コンパイラ、Python 3.10+
- **USB 受信（`-Dusb=auto`）**: `pkg-config`、`libusb-1.0`、`/lib/firmware/isdbt_rio.inp`
- **SoapySDR クライアント（`-Dsoapysdr=auto`）**: C++17 コンパイラ、SoapySDR 0.8 以降の開発ファイル（pkg-config）
- **Web 表示・変換・高調波受信**: NumPy（`meson test` 実行時は SciPy も必要）

### 手順

```sh
meson setup build --prefix /usr/local
meson compile -C build
meson test -C build
meson install -C build
```

インストールせずに試す場合は `meson devenv -C build` を使用します。

<details>
<summary>ビルドオプション一覧（<code>meson.options</code>）</summary>

| オプション | 既定 / 値 | 説明 |
|---|---|---|
| `-Dusb` | `auto` / `enabled` / `disabled` | USB 受信ライブラリと `pxs1ud-rtl-tcp` をビルド（復調・表示専用機は `disabled` 可） |
| `-Disdbc` | `true` / `false` | `pxs1ud-isdbc` と `mirakc` 用ラッパー `pxs1ud-isdbc-bs` をビルド |
| `-Dsoapysdr` | `auto` / `enabled` / `disabled` | SoapySDR 受信モジュール `driver=pxs1ud` をビルド |
| `-Dspecan` | `auto` / `enabled` / `disabled` | `pxs1ud-specan` と `pxs1ud-scan` を導入（`auto` は NumPy 検出時に有効） |
| `-Dnative_cpu` | `auto` / `enabled` / `disabled` | `-march=native` の付与（配布パッケージ作成時は `disabled`） |
| `-Dfirmware_stock` 等 | パス / 接頭辞 | `firmware` テストスイート用の外部ツール指定（`-Dghidra_processor`, `-Darc_tool_prefix`） |

</details>

---

## 生 I/Q の取得（`pxs1ud-iq`）

```sh
# パッチ済みファームウェアをロード（別パス指定は --stock FILE）
pxs1ud-iq load

# 生 I/Q をディレクトリ保存（capture.json 付き）→ complex64 NPZ へ変換
pxs1ud-iq capture 435000000 iq_out --profile raw16 --seconds 5
pxs1ud-iq capture 493250000 iq19_out --profile raw19 --seconds 5
pxs1ud-iq decode iq_out iq_out.npz

# 符号付き I/Q を標準出力へ連続配信（full12 は int16 LE、他は int8）
pxs1ud-iq stream 435000000 --profile raw12 > stream.iq

# VHF 局発の奇数次高調波混合を RF 基準の SigMF（cf32_le, 公称 3 Msps）で記録
pxs1ud-iq harmonic 335000000 iq335-h3 --seconds 2
```

- **取得長**: `--seconds`（1 バンク単位で切り上げ、最大 340 秒）または `--banks` で指定。`stream` で省略すると `Ctrl-C` まで継続します。
- **高調波受信（`harmonic`）**: `--order 3|5`・`--if-hz` で 3 次・5 次混合の周波数軸を補正して SigMF 保存し、`core:sample_rate` に実効サンプルレートを記録します（`capture.json` では `rate_num / rate_den`）。

### ゲイン・アナログ LPF の共通オプション

`capture` / `stream` / `harmonic` / `pxs1ud-scan` で共通指定できます（省略または `0` で自動、取得終了時に元の設定へ復元）。

| オプション | 範囲 | 内容 |
|---|---|---|
| `--lna` | `1..5` | 356 MHz 以上は UHF LNA 段。356 MHz 未満は UHF LNA→VHF ミキサ結合（既定は高感度 `0x3f`、強電界・CATV では `1..4` で減衰） |
| `--mixer` | `1..7` | RF ミキサゲイン段 |
| `--pga` | `6..89` | ベースバンド PGA（約 0.5 dB/step） |
| `--lpf` | `1..7` | **広帯域 LPF**（`raw16` 実測 −3 dB 全幅: `1.8 / 3.4 / 5.0 / 7.2 / 10.0 / 10.8 / 11.4 MHz`） |
| `--lpf` | `8..11` | **単局狭帯域 LPF**（`full12` 実測 −3 dB 全幅: `282 / 346 / 392 / 486 kHz`、±1 MHz で −36〜−43 dB 減衰）※ |

<sub>※ `lpf=8..11` を自動ゲインで使う場合、DMA 開始前に LPF を事前適用して純正 AGC を狭帯域信号へ整定させ、終了時に広帯域へ戻します。</sub>

---

## ネットワーク配信（`pxs1ud-rtl-tcp`）

```sh
pxs1ud-rtl-tcp --host 127.0.0.1 --rtl-tcp-port 1234 --iq-port 1235 --iq-unix /run/user/1000/pxs1ud-iq.sock
```

- **自動ロード**: 起動時にパッチ未適用なら自動で SRAM へロードします（`--stock FILE` で純正 FW パス指定可）。
- **排他制御（後勝ち）**: 最後に接続したクライアントが受信機を引き継ぎます（SDR 接続で進行中の ISDB-C 録画は中断、逆に `pxs1ud-isdbc` 起動で SDR 接続を切断）。前の USB 転送の後処理を完了してから次へ渡します。
- **`rtl_tcp` ポート（既定 `:1234`）**: SDR++・GQRX 等に対応。符号なし 8 bit I/Q を配信し、要求レートは最寄りの対応値（`1 / 1.2 / 1.5 / 2 / 2.4 / 3 / 6 / 12 / 14.8 / 16.2667 / 19.4667 Msps`）へ丸めます。手動ゲインは PGA（`6..89`）を調整し、自動へ戻すことも可能です。
- **ゲイン・LPF の適用単位**: サーバー起動時の `--lna` / `--mixer` / `--lpf` は `rtl_tcp` ポート全体に適用されます。ネイティブポート（`:1235` / `--iq-unix`）ではリクエストごとに個別指定できます。

---

## SoapySDR で受信する

`pxs1ud-rtl-tcp` のネイティブ I/Q ポートを RX 1ch の SoapySDR デバイスとして使用できます。ビルドツリーで試すには以下を実行します。

```sh
meson setup build -Dsoapysdr=enabled
meson compile -C build
meson devenv -C build SoapySDRUtil --find="driver=pxs1ud"
meson devenv -C build SoapySDRUtil --probe="driver=pxs1ud,endpoint=localhost:1235,profile=full12"
```

- **接続先**はデバイス引数 `endpoint`、環境変数 `PXS1UD_IQ_ENDPOINT`、既定の `auto` の順で決まります。絶対パスは Unix ソケット、`host:port` は TCP です。`auto` は `pxs1ud-isdbc --endpoint auto` と同じ順にローカルソケットを試し、最後に `localhost:1235` へ接続します。列挙・probe は受信中のクライアントを維持します。ストリームを有効化すると受信権が移り、後続クライアントに引き継いだ側はストリームエラーで終了します。
- **プロファイル**はデバイス引数または設定 `profile` で指定します。`auto` は最も近い公称レートを選びます。2.4 / 12 Msps は `CS8` で `raw12`、`CS16` / `CF32` で `full12`、1 / 1.2 / 1.5 / 2 / 3 / 6 Msps は `fir4` です。`stride` の対応レートは 3 / 4 / 6 / 12 Msps です。90 MHz の倍数付近（例 91.8 MHz）はクロックシフトの影響を避けるため `raw14`（14.8 Msps）を指定してください。受信開始後の `getSampleRate()` はサーバーの実効レートをクライアントの間引き比で割った値です。
- **サンプル値**は符号付き I, Q の順です。`CS16`（fullScale 32768）は `full12` の ADC 値を 16 倍、8 bit 入力を 256 倍したスケールです。間引きなしの範囲はそれぞれ −32768…32752、−32768…32512 です。FIR 適用時は −32768…32767 に飽和します。`CS8` は上位 8 bit（fullScale 128）、`CF32` は `CS16 / 32768` です。
- **受信設定**は `RF`（Hz）、`CORR`（整数 ppm）、個別ゲイン `LNA` / `MIXER` / `PGA`（段コード）です。全体ゲイン 0…41.5 dB は PGA 6…89 に対応します。AGC 有効時はサーバーへ PGA 0 を送り、ゲインの読み出しは保存した手動設定値を返します。帯域幅は 0 で自動、正の値で最寄りのアナログ LPF 幅を選びます。受信中の設定変更は同じ接続で停止・再開します。`fast_tune=true` で高速選局を指定できます。

`meson install` は選択した prefix 配下の SoapySDR モジュールディレクトリに配置します。独自 prefix の場合は、そのディレクトリを `SOAPY_SDR_PLUGIN_PATH` に追加してください。

ADS-B / Mode S の受信には `SOAPYSDR=yes` でビルドした dump1090-fa を使用できます。上流の実行ファイル名は `dump1090` です。2.4 Msps ではネイティブポート上の 12 Msps をクライアント側の FIR で 1/5 に間引くため、ローカル Unix ソケットまたは十分な帯域の LAN を推奨します。

```sh
meson devenv -C build dump1090 --device-type soapy \
    --device "driver=pxs1ud,endpoint=/run/pxs1ud/pxs1ud-iq.sock" \
    --bandwidth 5000000 --quiet --stats
```

---

## Web スペクトラムアナライザ（`pxs1ud-specan`）

リアルタイム PSD・ウォーターフォール・広帯域スイープ・ブラウザ音声復調を提供する Web UI（既定 `http://127.0.0.1:8074/`）です。`--host`（複数指定可）・`--port`・`--receiver`（`host:port` または Unix ソケット）を変更できます。

```sh
# リモートの pxs1ud-rtl-tcp へ SSH ポートフォワード経由で接続する例
ssh -NT -o ExitOnForwardFailure=yes -L 1235:127.0.0.1:1235 "$receiver_host"
pxs1ud-specan --receiver 127.0.0.1:1235
```

- **表示・受信制御**: 全 5 配信プロファイル＋`1–3 Msps` 狭帯域 FIR 表示、LNA / Mixer / PGA 固定、アナログ LPF 選択（`自動` 時は表示帯域に追従）、ワンタップ `単局狭帯域` ボタン（WFM `+100 kHz` / AM・NFM `+80 kHz`）、切断・一過性オーバーラン時の自動再接続。
- **解析操作**: 広帯域スイープ、Max/Min Hold、2 点マーカ（周波数・レベル差）、`1×–64×` ズーム／パン、IF 帯域補正、実効サンプルレート準拠の周波数軸（90 MHz 倍数付近のクロックシフト帯は `raw14` へ自動切替）。
- **クリーン表示・エントロピー**: リアルタイム DC・無変調スプリアス除去、デュアル LO 最小包絡線＋実波一覧、マルチ秒 STFT による時間エントロピー $Z_t$（σ）可視化（内蔵クロック・SSC コーム・水晶高調波を自動除外、検出波からワンタップ復調移動）。
- **ブラウザ音声復調（48 kHz Web Audio）**: WFM / NFM / 同期 AM（±2.5 kHz キャリア自動追尾・適応型 USB/LSB 合成・6 kHz / 300–3,000 Hz フィルタ）/ USB / LSB、スケルチ、Integer-N PLL 格子＋3 次クロック衝突帯回避＋`BQR1` 4 点自動最適 LO（`最適LO`・プリセット連動）。

---

## 実波スキャナ（`pxs1ud-scan`）

ネイティブ I/Q ポート（`--receiver`, 既定 `127.0.0.1:1235`）を使い、偽像・スプリアス・高調波を除外して実波のみを一覧出力します。

```sh
pxs1ud-scan 76M 108M
pxs1ud-scan 380M 476M --show-rejected
pxs1ud-scan 40M 960M --json scan.json

# 数秒間 STFT ＋時間エントロピーで微弱変調波・間欠バーストを探索
pxs1ud-scan 118M 137M --entropy --dwell 3.0
pxs1ud-scan --entropy --pga 18 --dwell 5 398M 400M
```

- **通常スキャン**: 全周波数を 2 つ以上の異なる LO から観測した最小包絡線で I/Q イメージや 3 次高調波折り返しを除去。さらに無変調 CW／クロック系スプリアス判定と `f/2`・`f/3` プローブによる高調波判定を行います。
- **エントロピースキャン（`--entropy`）**: 各 LO で連続受信（既定 `--dwell 3.0`, `FFT=8192`）し、下位パーセンタイル正規化による時間シャノンエントロピー $H_t(f)$ の低下量（`--z-threshold`, 既定 `5.0σ`）と複数 IF 照合で SNR 0 dB 前後の微弱波・間欠バーストを抽出（内蔵クロック・SSC コーム・水晶高調波除外、広帯域断片結合）。
- **高速選局**: PGA 手動固定時は同一バンド・同一 VCO 校正区間内で RF 専用リチューンを実施。自動 PGA 時も `--fast-tune` で試行でき、区間外・アンロック時は通常選局へ戻ります。
- **プロファイル自動選択（`--profile auto`）**: 通常時は `raw12`（90 MHz 倍数付近のクロックシフト帯のみ `raw14`）、`--entropy` 時は `raw14` を選択します。`--lna` / `--mixer` / `--pga` / `--lpf` 指定可。

---

## ISDB-C 復調と `mirakc` 連携（`pxs1ud-isdbc`）

ネイティブ I/Q ポート（`raw12` [既定] / `raw14` / `raw16` / `raw19` / `full12`）から J.83 Annex C（5.274 MBd・64-QAM）復調と TSMF（JCTEA STD-007, PID `0x002F`）の指定 TS 抽出を行い、188 バイト MPEG-2 TS を標準出力へ書き出します。

```sh
pxs1ud-isdbc --endpoint auto --channel 435:0x1234 --b25 --seconds 10 --stats > output.ts
```

| オプション | 説明 |
|---|---|
| `--endpoint` | `host:port` / Unix パス / `auto`（ローカル Unix ソケット優先、なければ `127.0.0.1:1235`） |
| `--channel` | `周波数(MHz):TS_ID` 形式で受信対象を指定 |
| `--b25` | 選局・復調と並行してスマートカードを初期化し、`libaribb25.so.0` を `dlopen` してプロセス内で MULTI2 復号 |
| `--seconds` | 取得秒数（ドロップ発生や対象 TS 未検出時は非ゼロ終了。省略または `0` で連続受信） |
| `--stats` | 終了時に CFO・MER・Reed-Solomon 訂正数・TSMF 統計を JSON で標準エラーへ出力 |

**`mirakc` 連携**: ラッパースクリプト `pxs1ud-isdbc-bs` と設定例 `mirakc/mirakc-bs-config.yml` を同梱しています。コンテナ側に `/run/pcscd`、I/Q 用 Unix ソケットのディレクトリ、ホスト共有ライブラリ（`/opt/recisdb-host`）をマウントし、`pxs1ud-isdbc` と `pxs1ud-isdbc-bs` を配置して利用します。

---

## I/Q プロファイル一覧

| プロファイル | 公称サンプルレート | ビット幅 | USB 転送量 | 特徴・用途 |
|---|---:|---:|---:|---|
| `raw19` | 19.4667 Msps（`58.4M / 3`） | 8 bit | 38.93 MB/s | 最高レート（バス 255 MHz / サンプル 292 MHz）。USB 混雑・保存遅延で停止する場合あり |
| `raw16` | 16.2667 Msps（`48.8M / 3`） | 8 bit | 32.53 MB/s | 高レート広帯域（バス 212 MHz / サンプル 244 MHz） |
| `raw14` | 14.8 Msps | 8 bit | 29.6 MB/s | 標準バスクロックでの広帯域観測（サンプル 222 MHz）。クロックシフト帯回避にも使用 |
| `full12` | 12.0 Msps | 12 bit | 36.0 MB/s | ADC 12 bit 可逆パック（`XOR24`、`stream` 時は 16 bit 展開で 48 MB/s） |
| `raw12` | 12.0 Msps | 8 bit | 24.0 MB/s | 配信・1 ch 復調のデフォルト |
| `fir4` | 6.0 Msps | 8 bit | 12.0 MB/s | チューナ側 4 タップ対称 FIR フィルタによる 1/2 間引き |
| `stride` | `12.0 Msps ÷ 間引き比` | 8 bit | 6.0–24.0 MB/s | `capture` のデフォルト（間引き比 `1–4`、ビットシフト `0–4`） |

※ 12 Msps 系（`raw12` / `full12` / `fir4` / `stride`）は純正 FW のスプリアス回避で選局時にサンプルクロックが変動する場合があるため、メタデータと配信ヘッダに実効サンプルレートを出力します。

---

## ネイティブ I/Q プロトコル

既定 `:1235` または `--iq-unix` で **1 行 1 JSON** の制御メッセージを送受信します。受信機を取得すると `ready` が返り、後続接続へ引き継がれた側は `cause: "preempted"` の `error` を受けて終了します。

- **リクエスト（`op`）**:
  - `stream`: `hz`
  - `sweep`: `start_hz`, `stop_hz`, `step_hz`, `banks`
  - `stop`: 接続維持のまま現行取得を停止
  - 共通フィールド: `profile`, `decim`, `shift`, `ppm`, `pga`, `lna`（`0..5`）, `mixer`（`0..7`）, `lpf`（`0..11`）, `fast_tune`, `id`（省略時は `0`、`start` に適用値が返る）
- **レスポンス**:
  `start`（`rate_num / rate_den`, `effective_rate_num / effective_rate_den`）→ `data`（直後に `n` バイトの生データ）→ `terminal`（取得バンク数・終了コード）→ `end`（ロック失敗時は `skip`、異常時は `error`）

| `format` | 対象プロファイル | データ形式 |
|---:|---|---|
| `0` | `stride`（`shift` 0–3） | 符号付き 8 bit `I0 Q0 I1 Q1` |
| `1` | `fir4` | オフセットバイナリ 8 bit `I0 I1 Q0 Q1` |
| `2` | 旧版互換（`ISDB-IQ3` 録画復号用） | 符号付き 8 bit `I0 I1 Q0 Q1` |
| `3` | `raw12` / `raw14` / `raw16` / `raw19` / `stride`（`shift=4`） | 32 bit LE ワードを 4 bit 右ローテートで符号付き `I0 I1 Q0 Q1` |
| `4` | `full12` | `XOR24`（I/Q 4 サンプル＝96 bit を 32 bit LE × 3 ワードへ可逆パック） |

---

## 詳細ドキュメント

- [docs/hardware-spec.md](docs/hardware-spec.md) — SoC・RF・USB・メモリマップ・確定済みレジスタ一覧を含むハードウェア仕様書
- [docs/hardware-limits.md](docs/hardware-limits.md) — I/Q 連続取得の限界（クロック・USB 2.0 実効帯域・ARC700 処理時間・RF/IF 特性・受信確認済み周波数）

## ライセンス

ソースコードは [Apache-2.0](LICENSE-APACHE) または [MIT](LICENSE-MIT) のデュアルライセンスです。

USB 受信ライブラリは `libusb-1.0`（LGPL-2.1-or-later）へ動的リンクし、`pxs1ud-isdbc` は `--b25` 指定時のみ `dlopen("libaribb25.so.0")` を呼び出します。各外部ライブラリにはそれぞれのライセンスが適用されます。

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
