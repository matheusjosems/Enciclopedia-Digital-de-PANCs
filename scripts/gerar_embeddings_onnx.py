"""
Script offline para preparar o modelo ResNet-50 ONNX (extrator de embeddings 2048-d)
e gerar o índice de embeddings das plantas cadastradas no banco SQLite (pancs.db).

Uso:
    python scripts/gerar_embeddings_onnx.py
"""

import argparse
import sys
from pathlib import Path
from typing import List

import numpy as np
import onnx
import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from database import SessionLocal  # noqa: E402
from models.planta import Planta  # noqa: E402
from services.ia_onnx_service import (  # noqa: E402
    DEFAULT_EMBEDDINGS_PATH,
    DEFAULT_MODEL_PATH,
    extrair_embedding_resnet50,
    limpar_cache_onnx,
    normalizar_l2,
)

RESNET50_ONNX_URL = (
    "https://github.com/onnx/models/raw/main/validated/vision/classification/resnet/model/resnet50-v2-7.onnx"
)
CACHE_IMAGENS_DIR = ROOT_DIR / "data" / "plant_images"


def baixar_arquivo(url: str, destino: Path, timeout: int = 60) -> None:
    destino.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        with open(destino, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)


def preparar_modelo_resnet50_embeddings(model_path: Path, force: bool = False) -> Path:
    """
    Garante a existência do modelo ResNet-50 ONNX configurado para retornar
    o vetor de embedding da penúltima camada (antes da cabeça de 1000 classes).
    """
    if model_path.exists() and not force:
        print(f"Modelo ResNet-50 ONNX já disponível em: {model_path}")
        return model_path

    raw_model_path = model_path.parent / "resnet50-v2-7.raw.onnx"
    if not raw_model_path.exists() or force:
        print(f"Baixando ResNet-50 ONNX de {RESNET50_ONNX_URL} ...")
        baixar_arquivo(RESNET50_ONNX_URL, raw_model_path, timeout=120)

    print("Extraindo subgrafo de embeddings (removendo camada classificadora final)...")
    modelo = onnx.load(str(raw_model_path))
    input_name = modelo.graph.input[0].name
    output_name = modelo.graph.output[0].name

    # Localiza o nó que produz a saída final (geralmente Gemm ou MatMul) e pega sua entrada
    embedding_tensor = output_name
    for node in reversed(modelo.graph.node):
        if output_name in node.output and node.op_type in {"Gemm", "MatMul", "Add"}:
            # Se for Add (bias), continua procurando o MatMul/Gemm anterior
            if node.op_type == "Add":
                alvo = node.input[0]
                for prev in reversed(modelo.graph.node):
                    if alvo in prev.output and prev.op_type in {"Gemm", "MatMul"}:
                        embedding_tensor = prev.input[0]
                        break
            else:
                embedding_tensor = node.input[0]
            break

    model_path.parent.mkdir(parents=True, exist_ok=True)
    if embedding_tensor != output_name:
        onnx.utils.extract_model(
            str(raw_model_path),
            str(model_path),
            [input_name],
            [embedding_tensor],
        )
        print(f"Modelo de embeddings salvo em: {model_path} (tensor: {embedding_tensor})")
    else:
        raw_model_path.replace(model_path)
        print(f"Modelo salvo diretamente em: {model_path}")

    raw_model_path.unlink(missing_ok=True)
    return model_path


def gerar_indice_embeddings(
    model_path: Path = DEFAULT_MODEL_PATH,
    embeddings_path: Path = DEFAULT_EMBEDDINGS_PATH,
    force_model: bool = False,
) -> int:
    preparar_modelo_resnet50_embeddings(model_path, force=force_model)
    limpar_cache_onnx()

    CACHE_IMAGENS_DIR.mkdir(parents=True, exist_ok=True)
    embeddings_path.parent.mkdir(parents=True, exist_ok=True)

    db = SessionLocal()
    try:
        plantas: List[Planta] = db.query(Planta).order_by(Planta.id_planta).all()
    finally:
        db.close()

    if not plantas:
        print("Nenhuma planta encontrada no banco de dados.")
        return 1

    ids_ok: List[int] = []
    vetores: List[np.ndarray] = []
    falhas = 0

    print(f"Indexando {len(plantas)} plantas cadastradas...")
    for planta in plantas:
        if not planta.foto_url:
            print(f"  [SKIP] Planta {planta.id_planta} ({planta.nome_popular}) sem foto_url.")
            falhas += 1
            continue

        img_cache = CACHE_IMAGENS_DIR / f"planta_{planta.id_planta}.img"
        try:
            if not img_cache.exists():
                baixar_arquivo(planta.foto_url, img_cache, timeout=30)
            emb = extrair_embedding_resnet50(img_cache, model_path=model_path)
            ids_ok.append(planta.id_planta)
            vetores.append(emb)
            print(f"  [OK] {planta.id_planta:02d} - {planta.nome_popular} (dim={emb.shape[0]})")
        except Exception as exc:
            falhas += 1
            img_cache.unlink(missing_ok=True)
            print(f"  [ERRO] {planta.id_planta:02d} - {planta.nome_popular}: {exc}")

    if not vetores:
        print("Nenhum embedding pôde ser gerado.")
        return 1

    matriz = normalizar_l2(np.vstack(vetores))
    np.savez_compressed(
        embeddings_path,
        ids_plantas=np.asarray(ids_ok, dtype=np.int64),
        embeddings=matriz.astype(np.float32),
    )
    print(
        f"\nÍndice salvo em {embeddings_path}: "
        f"{len(ids_ok)} plantas indexadas, {falhas} falhas, dimensão {matriz.shape[1]}."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Gera embeddings ResNet-50 ONNX para as PANCs cadastradas.")
    parser.add_argument("--model-path", type=Path, default=DEFAULT_MODEL_PATH)
    parser.add_argument("--output-path", type=Path, default=DEFAULT_EMBEDDINGS_PATH)
    parser.add_argument("--force-model", action="store_true", help="Força re-download do modelo ONNX.")
    args = parser.parse_args()
    return gerar_indice_embeddings(
        model_path=args.model_path,
        embeddings_path=args.output_path,
        force_model=args.force_model,
    )


if __name__ == "__main__":
    raise SystemExit(main())
