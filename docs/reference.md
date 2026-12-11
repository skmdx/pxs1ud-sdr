# リファレンス（オプション・プロファイル・プロトコル）

[README.md](../README.md) から分離した詳細仕様です。ハードウェア内部構造や実測限界は [hardware-spec.md](hardware-spec.md)・[hardware-limits.md](hardware-limits.md) を参照してください。

## 目次

- [ビルドオプション（`meson.options`）](#ビルドオプションmesonoptions)
- [I/Q プロファイル](#iq-プロファイル)
- [ゲイン・アナログ LPF](#ゲインアナログ-lpf)
- [ツール別詳細](#ツール別詳細)
- [SoapySDR モジュール仕様（`driver=pxs1ud`）](#soapysdr-モジュール仕様driverpxs1ud)
- [ネイティブ I/Q プロトコル](#ネイティブ-iq-プロトコル)

---

## ビルドオプション（`meson.options`）

| オプション | 既定 / 値 | 説明 |
|---|---|---|
| `-Dusb` | `auto` / `enabled` / `disabled` | USB 受信ライブラリと `pxs1ud-rtl-tcp` をビルド（復調・表示専用機は `disabled` 可） |
| `-Disdbc` | `true` / `false` | `pxs1ud-isdbc` と `mirakc` 用ラッパー `pxs1ud-isdbc-bs` をビルド |
| `-Dsoapysdr` | `auto` / `enabled` / `disabled` | SoapySDR 受信モジュール `driver=pxs1ud` をビルド |
| `-Dspecan` | `auto` / `enabled` / `disabled` | `pxs1ud-specan` と `pxs1ud-scan` を導入（`auto` は NumPy 検出時に有効） |
| `-Dnative_cpu` | `auto` / `enabled` / `disabled` | `-march=native` の付与（配布パッケージ作成時は `disabled`） |
| `-Dfirmware_stock` | `""`（パス） | `firmware` テストスイート用の純正 `isdbt_rio.inp` パス |
| `-Dghidra_processor` | `""`（パス） | `firmware` テストスイート用の Ghidra ARCompact プロセッサモジュール |
| `-Darc_tool_prefix` | `arc-linux-gnu-` | `firmware` テストスイート用の GNU ARC binutils 接頭辞 |

---

## I/Q プロファイル

| プロファイル | 公称サンプルレート | ビット幅（I、Q 各成分） | I/Q ペイロード | 特徴・用途 |
|---|---:|---:|---:|---|
| `raw20` | 20 Msps | 8 bit | 40.00 MB/s | 20 MHz の瞬時スパン。5 秒の記録で 200 MB |
| `raw19` | 19.4667 Msps（`58.4M / 3`） | 8 bit | 38.93 MB/s | 従来の 19.4667 Msps で記録・配信 |
| `raw16` | 16.2667 Msps（`48.8M / 3`） | 8 bit | 32.53 MB/s | 高レート広帯域（バス 212 MHz / サンプル 244 MHz） |
| `raw14` | 14.8 Msps | 8 bit | 29.6 MB/s | 標準バスクロックでの広帯域観測（サンプル 222 MHz）。クロックシフト帯回避にも使用 |
| `full12` | 12.0 Msps | 12 bit | 36.0 MB/s | ADC 12 bit 可逆パック（`XOR24`、`stream` 時は 16 bit 展開で 48 MB/s） |
| `raw12` | 12.0 Msps | 8 bit | 24.0 MB/s | `capture` / `stream`・配信・1 ch 復調のデフォルト |
| `fir4` | 6.0 Msps | 8 bit | 12.0 MB/s | チューナ側 4 タップ対称 FIR フィルタによる 1/2 間引き |
| `full2p4` | 2.4 Msps | 12 bit | 7.2 MB/s | PLL2 直接分周（`M2=72, P2=12`）による ADC 12 bit 可逆パック（`XOR24`） |
| `full1p05` | 1.05 Msps | 12 bit | 3.15 MB/s | PLL2 直接分周（`M2=63, P2=24`）による ADC 12 bit 可逆パック（VDL2 `1.05M / 525k / 350k / 210k / 105k` 直結） |

- **実効サンプルレート変動**: 12 Msps 系（`raw12` / `full12` / `fir4`）は純正 FW のスプリアス回避で選局時にサンプルクロックが変動する場合があるため、メタデータ（`capture.json` の `rate_num / rate_den`）および配信ヘッダに実効サンプルレートを出力します。`full2p4` / `full1p05` は取得中のみ `PLL2` を `36 MHz` / `15.75 MHz` 固定へ切替えるため（終了時に元の `PLL2` を復元）、クロックシフトの影響を受けません。
- **90 MHz 倍数付近の注意**: 例として `91.8 MHz` 周辺ではクロックシフトにより `full12` が USB 帯域上限を超える場合があるため、`raw14`（14.8 Msps）または `raw12` を使用してください。

---

## ゲイン・アナログ LPF

`pxs1ud-iq`（`capture` / `stream` / `harmonic`）および `pxs1ud-scan` で共通指定できます。省略または `0` で自動制御となり、取得終了時に元の設定へ復元します。

| オプション | 範囲 | 内容 |
|---|---|---|
| `--lna` | `1..5` | 356 MHz 以上は UHF LNA 段。356 MHz 未満は UHF LNA→VHF ミキサ結合（既定は高感度 `0x3f`、強電界・CATV では `1..4` で減衰） |
| `--mixer` | `1..7` | RF ミキサゲイン段 |
| `--pga` | `6..89` | ベースバンド PGA（約 0.5 dB/step） |
| `--lpf` | `1..7` | **広帯域 LPF**（`raw16` 実測 −3 dB 全幅: `1.8 / 3.4 / 5.0 / 7.2 / 10.0 / 10.8 / 11.4 MHz`） |
| `--lpf` | `8..11` | **単局狭帯域 LPF**（`full12` 実測 −3 dB 全幅: `282 / 346 / 392 / 486 kHz`、±1 MHz で −36〜−43 dB 減衰） |

※ `lpf=8..11` を自動ゲインで使う場合、DMA 開始前に LPF を事前適用して純正 AGC を狭帯域信号へ整定させ、終了時に広帯域へ戻します。

---

## ツール別詳細

### `pxs1ud-iq`

- **取得長**: `--seconds`（1 バンク単位で切り上げ、最大 340 秒）または `--banks` で指定。`stream` で省略すると `Ctrl-C` まで継続します。
- **ファームウェア指定**: `load --stock FILE` で `/lib/firmware/isdbt_rio.inp` 以外の純正ファームウェアを指定可能。
- **高調波受信（`harmonic`）**: VHF/UHF 局発（`32.05–1,255.5 MHz`）の奇数次混合（`--order 3|5|7|9|11`、`--if-hz` でオフセット調整）に対応し、`1,255.5 MHz` 超の目標 RF を含め周波数軸を RF 基準へ補正して SigMF（`cf32_le`, 公称 3 Msps）で保存します（`core:sample_rate` に実効サンプルレート、`core:description` に `VHF LO` / `UHF LO` を記録）。基本波や他次数が重畳するため、同定には 2 点以上の LO シフト確認が必要です。

### `pxs1ud-rtl-tcp`

- 起動時に受信機のバージョンを照合し、必要に応じて `ISDB-IQ26` を SRAM にロードします。純正ファームウェアは `--stock FILE` で指定できます。
- **排他制御（後勝ち）**: 最後に接続したクライアントが受信機を引き継ぎます。前の USB 転送の後処理を完了してから次へ渡します。
- `rtl_tcp` の既定ポート `:1234` は符号なし 8 bit I/Q を配信します。`raw19` は `19466667` Hz、`raw20` は `20000000` Hz を要求します。低レートでは `full1p05`、`full2p4`、`fir4` の整数間引き、および `full2p4`・`fir4` の有理数比 FIR リサンプルを利用できます。要求レートを生成できない場合は最も近い離散レートを選びます。手動ゲインは PGA（`6..89`）で調整します。
- **ゲイン・LPF の適用単位**: サーバー起動時の `--lna` / `--mixer` / `--lpf` は `rtl_tcp` ポート全体に適用されます。ネイティブポート（`:1235` / `--iq-unix`）ではリクエストごとに個別指定できます。

### `pxs1ud-specan`

- `--host`（複数指定可）・`--port`（既定 `8074`）・`--receiver`（`host:port` または Unix ソケット）を指定可能。
- **表示・受信制御**: 全配信プロファイル＋`240 ksps–3 Msps` 狭帯域 FIR 表示、LNA / Mixer / PGA 固定、アナログ LPF 選択（`自動` 時は表示帯域に追従）、ワンタップ `単局狭帯域` ボタン（WFM `+100 kHz` / AM・NFM `+80 kHz`）、切断・一過性オーバーラン／`usb_queue_full` 時の自動再接続。
- **解析操作**: 広帯域スイープ、Max/Min Hold、2 点マーカ（周波数・レベル差）、`1×–64×` ズーム／パン、IF 帯域補正、実効サンプルレート準拠の周波数軸（90 MHz 倍数付近は `raw14` へ自動切替）。
- **クリーン表示・エントロピー**: リアルタイム DC・無変調スプリアス除去、デュアル LO 最小包絡線＋実波一覧、マルチ秒 STFT による時間エントロピー $Z_t$（σ）可視化（内蔵クロック・SSC コーム・水晶高調波を自動除外、検出波からワンタップ復調移動）。
- **ブラウザ音声復調（48 kHz Web Audio）**: WFM / NFM / 同期 AM（±2.5 kHz キャリア自動追尾・適応型 USB/LSB 合成・6 kHz / 300–3,000 Hz フィルタ）/ USB / LSB、スケルチ、PLL 格子（Integer-N / 半整数等）＋3 次クロック衝突帯回避＋`BQR1` 4 点自動最適 LO（`最適LO`・プリセット連動）。

### `pxs1ud-scan`

- **接続先・逐次出力**: `--receiver` でネイティブ I/Q ポートを指定（既定 `127.0.0.1:1235`、Unix ソケット可）。テキスト出力時はデュアル LO 観測が確定した周波数帯から検出行をリアルタイムに標準出力へ逐次出力し、全帯域確定後の差分があれば末尾に追記します（`--json -` 時は完了時に単一 JSON を出力、`Ctrl-C` は終了コード `130` で中断）。除外された候補も確認する場合は `--show-rejected` を付与します。
- **通常スキャン**: 全周波数を 2 つ以上の異なる LO から観測した最小包絡線で I/Q イメージや 3 次高調波折り返しを除去。さらに無変調 CW／クロック系スプリアス判定（非整数 0.25 MHz 格子上の AM/VOR 搬送波保護、広帯域チャネル上の狭帯域スパイク分離）、帯域内周期トーンコーム・水晶高調波系列・周期／SSC コーム・広帯域奇数次 LO 高調波エイリアス除外、`f/2`・`f/3` プローブによる高調波判定を行います。
- **エントロピースキャン（`--entropy`）**: 各 LO で連続受信（既定 `--dwell 3.0`, `FFT=8192`）し、下位パーセンタイル正規化による時間シャノンエントロピー $H_t(f)$ の低下量（`--z-threshold`, 既定 `5.0σ`）と複数 IF 照合で SNR 0 dB 前後の微弱波・間欠バーストを抽出（内蔵クロック・`SYSclk` 副高調波・SSC／広域周期コーム・水晶高調波除外、広帯域断片結合）。
- **高速選局**: PGA 手動固定時は同一バンド・同一 VCO 校正区間内で RF 専用リチューンを実施。自動 PGA 時も `--fast-tune` で試行でき、区間外・アンロック時は通常選局へ戻ります。
- **プロファイル自動選択（`--profile auto`）**: 通常時は `raw12`（90 MHz 倍数付近のみ `raw14`）、`--entropy` 時は `raw14` を選択します。`--lna` / `--mixer` / `--pga` / `--lpf` 指定可。

### `pxs1ud-isdbc`

- J.83 Annex C（5.274 MBd・64-QAM）復調と TSMF（JCTEA STD-007, PID `0x002F`）の指定 TS 抽出を行い、188 バイト MPEG-2 TS を標準出力へ出力します。

| オプション | 説明 |
|---|---|
| `--endpoint <host:port\|/path\|auto>` | 接続先（`auto` は `$XDG_RUNTIME_DIR/pxs1ud-iq.sock` → `/run/pxs1ud/pxs1ud-iq.sock` → `/run/user/<uid>/pxs1ud-iq.sock` → `localhost:1235` の順に試行） |
| `--channel <MHz\|Hz\|Cnn>[:<tsid>]` | 受信周波数と TSMF の TSID（省略時は `--tsid` または自動） |
| `--profile <name>` | `raw12`（既定） / `raw14` / `raw16` / `raw19` / `raw20` / `full12` |
| `--tsid <hex\|dec>` | TSMF TSID フィルタの上書き（`0` = 自動） |
| `--b25` | 選局・復調と並行してスマートカードを初期化し、`libaribb25.so.0` を `dlopen` してプロセス内で MULTI2 復号 |
| `--seconds <sec>` | 取得秒数（ドロップ発生や対象 TS 未検出時は非ゼロ終了。省略または `0` で連続受信） |
| `--stats` | 終了時に CFO・MER・Reed-Solomon 訂正数・TSMF 統計を JSON で標準エラーへ出力 |

- **`pxs1ud-isdbc-bs`（`mirakc/mirakc-bs-tune.sh`）**: `--endpoint auto` と `--b25` を既定付与するラッパーです。コンテナ内に `/opt/recisdb-host/usr/lib64/ld-linux-x86-64.so.2` が存在する場合は、ホスト側のローダと共有ライブラリ（`libgcc` 等を含む）経由で `pxs1ud-isdbc` を起動します。

---

## SoapySDR モジュール仕様（`driver=pxs1ud`）

- **接続先解決順**: デバイス引数 `endpoint` → 環境変数 `PXS1UD_IQ_ENDPOINT` → 既定 `auto`（探索順は `pxs1ud-isdbc` と共通）。絶対パスは Unix ソケット、`host:port` は TCP。
- **非破壊列挙**: `--find` / `--probe` はソケットへ接続せず（ローカルソケットの `stat` のみ）、稼働中のクライアントを維持します。`activateStream` で初めて接続し、後続クライアントへ受信権が移った場合は自動再接続せずストリームエラーで終了します。
- **プロファイルとレート選択**: デバイス引数または設定 `profile` で指定。`auto` は要求に最も近い公称レートを選びます。
  - `105 / 131.25 / 150 / 175 / 210 / 262.5 / 350 / 525 / 1,050 ksps`: `full1p05`（12 bit 直接取得、`1.05 Msps` 未満はクライアント側整数 FIR 間引き）
  - `240 / 300 / 400 / 480 / 600 / 800 ksps`・`1.2 / 2.4 Msps`: `full2p4`（12 bit 直接取得、`2.4 Msps` 未満はクライアント側 FIR 間引き）
  - `12 Msps`: `CS8` は `raw12`、`CS16` / `CF32` は `full12`
  - `1 / 1.5 / 2 / 3 / 6 Msps`: `fir4`（クライアント側 FIR 間引き）
  - `14.8 / 16.2667 / 19.4667 / 20 Msps` は、それぞれ `raw14` / `raw16` / `raw19` / `raw20`
  - 上記以外の要求レートでも、`full2p4`（`<= 2.4 Msps`）または `fir4`（`<= 6 Msps`）からの既約有理数比（`up <= 64, down <= 128`、例: VDL2 の `210k / 420k / 840k / 1.05M / 2.1 Msps` や `1.024 / 2.048 Msps`）で表せる場合はクライアント側ポリフェーズ FIR リサンプルで厳密レートを提供します。
  - 受信開始後の `getSampleRate()` は `サーバーの実効レート × up ÷ down` を返します。
- **サンプル形式・スケール**（符号付き `I, Q` 順）:
  - `CS16`（`fullScale=32768`）: `full12` / `full2p4` / `full1p05` は 12 bit ADC 値を 16 倍（間引きなし `−32768..32752`）、8 bit 入力は 256 倍（`−32768..32512`）。FIR 適用時は `−32768..32767` に飽和クランプ。
  - `CS8`（`fullScale=128`）: `CS16` の上位 8 bit。
  - `CF32`: `CS16 / 32768.0`。
- **受信設定**: `RF`（Hz）、`CORR`（整数 ppm）、個別ゲイン `LNA`（`0..5`）/ `MIXER`（`0..7`）/ `PGA`（`6..89`）。全体ゲイン `0..41.5 dB` は `PGA 6..89` に対応。AGC 有効時はサーバーへ `pga=0` を送信（読み出しは保持中の手動値）。帯域幅は `0` で自動、正の値で最寄りのアナログ LPF 幅を選択。受信中の設定変更は同一接続上で `stop` → 再 `stream` します。`fast_tune=true` 指定可。
- **配置先**: `meson install` は選択した prefix 配下の SoapySDR モジュールディレクトリへ `libpxs1udSupport.so` を配置します。独自 prefix の場合は `SOAPY_SDR_PLUGIN_PATH` に追加してください。

---

## ネイティブ I/Q プロトコル

既定 `:1235` または `--iq-unix` で **1 行 1 JSON** の制御メッセージを送受信します。受信機を取得すると `ready` が返り、後続接続へ引き継がれた側は `cause: "preempted"` の `error` を受けて終了します。

- **リクエスト（`op`）**:
  - `stream` は中心周波数 `hz` と任意の `banks` を指定します。`banks=0` または省略で連続受信します。
  - `sweep`: `start_hz`, `stop_hz`, `step_hz`, `banks`
  - `stop` 後は `terminal` → `end` まで読み取ると、同じ接続で次の `stream` を開始できます。
  - 共通フィールド: `profile`, `ppm`, `pga`, `lna`（`0..5`）, `mixer`（`0..7`）, `lpf`（`0..11`）, `fast_tune`, `id`（省略時は `0`、`start` に適用値と実効 `rate_num` / `rate_den` が返る）
- **レスポンス**:
  `start`（実効標本レート `rate_num / rate_den`）→ `data`（直後に `n` バイトの生データ）→ `terminal`（取得バンク数・終了コード）→ `end`（ロック失敗時は `skip`、異常時は `error`）

| `format` | 対象プロファイル | データ形式 |
|---:|---|---|
| `0` | `fir4` | オフセットバイナリ 8 bit `I0 I1 Q0 Q1` |
| `1` | `raw12` / `raw14` / `raw16` / `raw19` / `raw20` | 32 bit LE ワードを 4 bit 右ローテートで符号付き `I0 I1 Q0 Q1` |
| `2` | `full12` / `full2p4` / `full1p05` | `XOR24`（I/Q 4 サンプル＝96 bit を 32 bit LE × 3 ワードへ可逆パック） |
