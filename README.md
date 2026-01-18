# boxviz

PNG/AVIF/HEIF/JPEGの内部構造（チャンク/ボックス/セグメント）をツリーで可視化する簡易ツールです。
画像メタデータ（tEXt/EXIF/XMPなど）も読める範囲で表示し、構造の理解や比較に使えます。
Python標準ライブラリのみで動作します。

## 使い方

1. `input` フォルダに解析したいファイル（`.png` / `.avif` / `.heic` / `.jpg` / `.jpeg`）を配置します。
2. 以下を実行します。

```
python boxviz.py
```

複数ファイルがある場合は、順番に解析して表示し、ツリー結果は `output` フォルダに保存します。

## オプション

- `--input-dir` : 入力フォルダを指定（既定: `./input`）
- `--max-depth` : BMFFコンテナの再帰深さ（既定: `3`）
- `--output-dir` : ツリー結果の出力フォルダ（既定: `./output`）
- `--json` : 解析結果をJSONで出力
  - 1ファイルのみのときは、ファイルパスを指定できます（例: `--json output.json`）
  - 複数ファイルのときは、ディレクトリを指定してください（例: `--json output`）
- `--dump-items` : `iloc` を辿ってアイテムの先頭データを表示（Exif/XMP判定用）
- `--item-preview` : 先頭プレビューのバイト数（既定: `32`）
  - EXIFに `UserComment` がある場合は、文字列として表示します

## 例

```
python boxviz.py --input-dir input --max-depth 4
python boxviz.py --output-dir output
python boxviz.py --json output
python boxviz.py --dump-items --item-preview 64
python boxviz.py --input-dir samples --json result.json
```

## ライセンス

MIT License
