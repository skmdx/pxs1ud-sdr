# PX-S1UD の広帯域 I/Q 取得と ISDB-C 復調

`ISDB-IQ6` は Siano RIO の純正 ISDB-T 07.03.09 に適用する RAM オーバーレイです。
`capture` は検証済みの物理面を録画し、`stream` は符号付きの I, Q を交互に標準出力へ送ります。
単体 C 復調器は J.83 Annex C の 5.274 MBd・64-QAM を MPEG-2 TS に復調します。

| プロファイル | 出力標本レート | 入力語／面 | 用途 |
|---|---:|---:|---|
| `raw12` | 12 Msps | 680 | ライブ既定。間引きなし、24 MB/s |
| `full12` | 12 Msps | 340 | 間引きなし、各レーンの全12ビットを保存。録画 36 MB/s、標準出力 48 MB/s |
| `raw14` | 214/15 Msps | 256 | 間引きなし。取得時だけクロックを切替 |
| `fir4` | 6 Msps | 4,080 | 4 タップ対称 FIR、12 MB/s |
| `stride` | 12 Msps ÷ 間引き比 | 4,080 | 録画既定。間引き比 1～4、シフト 0～4 |

`--banks` は選んだプロファイルの物理面数です。同じ取得時間で比較するときは
`--seconds` を使います。端数は 1 面単位で切り上げます。
有限取得は最長 340 秒です。ライブで長さを省略すると Ctrl-C まで継続します。

## 導入と受信

受信には Linux、Python 3.10 以降、C コンパイラ、pkg-config、libusb-1.0 開発ファイルと USB インターフェースへのアクセス権が必要です。受信用共有ライブラリは初回に XDG キャッシュの `pxs1ud-sdr` 以下へビルドします。スペクトラム表示と録画デコードには NumPy、ホスト試験にはさらに SciPy が必要です。

Siano 純正ファームウェア・生成済みオーバーレイ・実行バイナリは同梱・再配布しません。利用者がディストリビューションのファームウェアパッケージ等から対応する `/lib/firmware/isdbt_rio.inp` を用意してください。起動時に Python が同梱の ARC アセンブリとリンカスクリプトを読み、ホストの RAM 上でのみ純正イメージと合成し、受信機の揮発 SRAM に転送します。受信機側のホストに ARC クロスツールは不要です。

純正の版名または既存の IQ オーバーレイの版名を確認してウォームロードします。
原本ハッシュ、転送チェックサム、起動後の版名を照合します。

```sh
python3 isdbt_iq_probe.py load
python3 isdbt_iq_probe.py capture "$frequency_hz" recording --banks 120 --decim 2 --shift 2
python3 isdbt_iq.py decode recording recording.npz
```

別の場所に純正ファームウェアを配置した場合は、`load --stock FILE` またはサーバの `--stock FILE` に渡します。

## 汎用 SDR とスペクトラムアナライザ

受信ホストで `python3 pxs1ud_rtl_tcp.py` を起動します。
標準の `rtl_tcp`（1234 番、SDR++ / GQRX 用）とネイティブ I/Q（1235 番）は同じ受信機を排他使用します。
同じホストでは `--iq-unix "$XDG_RUNTIME_DIR/pxs1ud-iq.sock"` で Unix ソケットを追加し、クライアントの `--endpoint` に同じパスを渡せます。
選局範囲は 32.05～1,255.5 MHz。Band 3 は 356 MHz から始まり、掃引は既知の VCO ギャップ（314 MHz 以上 356 MHz 未満）をスキップします。
359.53 MHz 付近では校正ごとにロックが揺らぐことがあります。356～360 MHz 付近では純正のスプリアス回避動作により、公称 12 Msps の実効標本レートが約 12.4 Msps になることがあります。
両ポートはループバックで待ち受け、使用後は DMA を停止します。
`rtl_tcp` は符号なし 8-bit 交互 I/Q を出力し、要求を最寄りの対応レートに合わせます。

別ホストからは次の転送を開き、もう一つの端末でアナライザを起動します。同一ホストなら転送は不要です。

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 1234:127.0.0.1:1234 -L 1235:127.0.0.1:1235 "$receiver"
python3 pxs1ud_specan.py --receiver 127.0.0.1:1235
```

ブラウザで `http://127.0.0.1:8074/` を開きます。LAN で使う場合は公開するプロセスの
`--host` に LAN アドレスを指定します（`--host` は複数指定可）。測定ホストには NumPy と C コンパイラが必要です。
ライブスパンでは 5 プロファイルと `stride` の間引き・シフトを選べます。サブスパンは
2.4 Msps に `raw12`、1 / 1.2 / 1.5 / 2 / 3 Msps に `fir4` を使い、測定ホストの FIR で間引きます。
表示単位は正規化した複素標本の dBFS/Hz です。IF 逆補償は測定済みの相対利得を補正します。
掃引は各中心で順次取得し、中央の 2/3 を線形電力で合成します。斜線は選局を省く既知の VCO 区間、
線の切れ目は未測定ビンです。掃引図のクリックでライブ表示に移れます。

ネイティブポートは接続時に `ready` または `busy` を返し、改行終端の JSON で `stream`（`hz`）または `sweep`（`start_hz`、
`stop_hz`、`step_hz`、`banks`）を受けます。共通引数は `profile`、`decim`、`shift`、
`ppm`、要求識別用の `id`。応答の `start` が形式と有理標本レートを示し、各 `data` 行に
続く `n` バイトが生ワイヤ I/Q です。各取得の `terminal` は受信面数と終了コード、
`end` は要求の終了を示します。同一接続で新要求または `stop` を送ると、有界停止後に切り替えます。

## ストリームの検証

`503` の `BQS3` 要求に対して、`693` の `IQB3` が最初の面番号、面数、周波数、
形式を返します。`504` は確定した送信数と処理時間を返します。最後のデータが制御応答の
後に到着する場合も、ホストは面番号、バイト数、フレーム数を照合してから録画を確定します。

`capture` は USB のバイト順を保持します。受信バッファを先に確保し、ファイルやパイプへの書込みを別スレッドで処理します。`capture.json` の
`wire_format` は `IQB3` の形式語の上位 8 ビットと一致します。

| ID | プロファイル | ワイヤー上の配置 | 表現 |
|---:|---|---|---|
| 0 | `stride`、シフト 0～3 | I0 Q0 I1 Q1 | 符号付き |
| 1 | `fir4` | I0 I1 Q0 Q1 | オフセットバイナリ |
| 2 | IQ3 の `raw12`、`raw14`、シフト 4 の `stride` | I0 I1 Q0 Q1 | 符号付き |
| 3 | IQ4 以降の同じ 3 経路 | 32 bit 語を右に 4 bit 回転すると I0 I1 Q0 Q1 | 符号付き、リトルエンディアン |
| 4 | `full12` | XOR24、4 標本を 3 個の 32 bit 語へ格納 | 各レーン符号付き 12 bit、無損失 |

`stream` は `full12` をリトルエンディアン int16（−2048～2047）、他のプロファイルを int8 として出力します。
`decode` は `capture.json` を使い、旧録画のワイヤ形式も識別して complex64 の NPZ に変換します。

広帯域プロファイルでは純正診断 RAM 8 KiB を取得中だけ借り、復元後に所有権を返します。
`raw14` は PLL とフロントエンドを同じプロファイルに設定し、最終 USB 送信の完了と 2 ms の静定後に元の設定を復元します。
全スロットの USB 完了を次回取得の開始条件とします。自発的なキュー満杯、上書き、
タイムアウトでは部分録画を残します。クロック復元失敗時には再取得をロックアウトします。

## オフラインビルドと試験

```sh
python3 verify_isdbt_iq.py --suite host --work "$work"
python3 verify_isdbt_iq.py --suite all --stock "$stock_firmware" --processor "$arc_module" \
  --tool-prefix "$prefix" --work "$work"
```

全試験には ARC binutils、unidasm、PyGhidra と ARCompact 言語モジュールを使います。
プロファイル表からアセンブラ定数を生成し、Python と GNU ARC binutils が生成した機械語とシンボル番地を照合します。
旧版の生成イメージがあれば `--reload-source` を版ごとに追加し、その版の HIF 処理からの再ロードも検証できます。
実機受入では各クロックの標本レート、連続取得中の欠落、終了後の選局と再ロードを確認します。

## 単体 C 復調器と mirakc 連携（ISDB-C BS）

`pxs1ud-isdbc` はネイティブ IQ サーバから 12 Msps の `raw12`（既定）または `full12` を受信し、J.83 Annex C の 64-QAM を復調します。`--channel MHz:TSID` で TSMF 多重から選んだ 188 バイト TS を標準出力に、`--stats` で MER・RS・出力統計を終了時に標準エラーへ出します。`--seconds` の省略または `0` は連続受信、正値は指定秒数の有限取得です。有限取得で入力が欠けた場合や指定 TS のパケットを出力できなかった場合は異常終了します。

```sh
gcc -O3 -march=native -fno-math-errno -fno-trapping-math -fno-signed-zeros -fassociative-math \
  -Wall -Wextra -Werror -c pxs1ud_isdbc.c -o pxs1ud_isdbc.o
gcc -O3 -march=native -Wall -Wextra -Werror -c isdbc_native.c -o isdbc_native.o
gcc -o pxs1ud-isdbc pxs1ud_isdbc.o isdbc_native.o -lm -lpthread -ldl
rm -f pxs1ud_isdbc.o isdbc_native.o
./pxs1ud-isdbc --channel "$channel" --b25 --seconds 5 --stats > decoded.ts
```

`--b25` は選局・復調と並行してカードを初期化し、抽出した TS を同じプロセスで復号します。省略時は抽出した TS をそのまま出力します。ラッパーは `--endpoint` の指定を優先し、省略時はローカルの Unix ソケットに接続します。ソケットを利用できない環境ではループバック TCP を使います。

`mirakc` コンテナではホストネットワーク、`/run/pcscd`、およびローカル Unix ソケット用の `/run/pxs1ud` を共有し、ホストの `/usr/lib64`・`/usr/lib/gcc`・`/etc/ld.so.conf.d` を `/opt/recisdb-host` 以下の対応する場所へ読み取り専用でマウントします。`/opt/bin` に復調器を `pxs1ud-isdbc.bin`、ラッパーを `pxs1ud-isdbc-bs` として配置し、`mirakc-bs-config.yml` の `channels` と `tuners` を既存設定へ統合します。

## ライセンス

このプロジェクトのソースは `Apache-2.0 OR MIT` です。利用者はいずれかを選択できます。[Apache-2.0](LICENSE-APACHE)・[MIT](LICENSE-MIT)

USB 受信ライブラリは libusb-1.0（LGPL-2.1-or-later）へ動的リンクします。復調器は `--b25` 指定時のみ `dlopen("libaribb25.so.0")` を使います。外部ライブラリには各配布元の条件が適用されます。libaribb25 v0.2.9 の配布アーカイブには Apache-2.0 の LICENSE が含まれます。

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in the work by you, as defined in the Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
