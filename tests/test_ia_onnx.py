"""
Testes automatizados do serviço alternativo de identificação por ResNet-50 ONNX e embeddings.
"""

import io
from pathlib import Path

import numpy as np
import onnx
from onnx import TensorProto, helper
from PIL import Image

from services import ia_onnx_service
from tests.conftest import TestingSessionLocal


def _criar_imagem_temp(tmp_path: Path, nome: str = "planta.jpg", cor=(40, 120, 45)) -> Path:
    caminho = tmp_path / nome
    Image.new("RGB", (300, 200), color=cor).save(caminho, format="JPEG")
    return caminho


def _criar_modelo_onnx_minimo(model_path: Path, dim_embedding: int = 8) -> Path:
    """
    Cria um modelo ONNX mínimo compatível com entrada (1, 3, 224, 224)
    que aplica GlobalAveragePool -> Flatten -> Gemm para produzir um embedding determinístico.
    """
    entrada = helper.make_tensor_value_info("input", TensorProto.FLOAT, [1, 3, 224, 224])
    saida = helper.make_tensor_value_info("embedding", TensorProto.FLOAT, [1, dim_embedding])

    rng = np.random.default_rng(42)
    pesos = rng.standard_normal((3, dim_embedding), dtype=np.float32)
    init_w = helper.make_tensor(
        "W", TensorProto.FLOAT, [3, dim_embedding], pesos.flatten().tolist()
    )

    node_gap = helper.make_node("GlobalAveragePool", ["input"], ["gap_out"])
    node_flat = helper.make_node("Flatten", ["gap_out"], ["flat_out"], axis=1)
    node_matmul = helper.make_node("MatMul", ["flat_out", "W"], ["embedding"])

    graph = helper.make_graph(
        [node_gap, node_flat, node_matmul],
        "resnet50_mock_embeddings",
        [entrada],
        [saida],
        initializer=[init_w],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 13)])
    model.ir_version = 8
    onnx.save(model, str(model_path))
    return model_path


def test_preprocessar_imagem_resnet50_formato(tmp_path):
    img_path = _criar_imagem_temp(tmp_path)
    tensor = ia_onnx_service.preprocessar_imagem_resnet50(img_path)
    assert tensor.shape == (1, 3, 224, 224)
    assert tensor.dtype == np.float32
    assert np.isfinite(tensor).all()


def test_normalizar_l2():
    v = np.array([3.0, 4.0], dtype=np.float32)
    v_norm = ia_onnx_service.normalizar_l2(v)
    assert np.isclose(np.linalg.norm(v_norm), 1.0, atol=1e-5)

    m = np.array([[3.0, 4.0], [0.0, 5.0]], dtype=np.float32)
    m_norm = ia_onnx_service.normalizar_l2(m)
    assert np.allclose(np.linalg.norm(m_norm, axis=1), [1.0, 1.0], atol=1e-5)


def test_extrair_embedding_e_identificar_por_similaridade(tmp_path):
    ia_onnx_service.limpar_cache_onnx()
    model_path = _criar_modelo_onnx_minimo(tmp_path / "mock_resnet50.onnx", dim_embedding=8)
    img_path = _criar_imagem_temp(tmp_path, "folha_verde.jpg", cor=(40, 120, 45))

    emb_query = ia_onnx_service.extrair_embedding_resnet50(img_path, model_path=model_path)
    assert emb_query.shape == (8,)
    assert np.isclose(np.linalg.norm(emb_query), 1.0, atol=1e-5)

    # Cria índice onde a planta 2 possui exatamente o mesmo embedding da foto de consulta
    emb_ortogonal_1 = ia_onnx_service.normalizar_l2(np.roll(emb_query, 1) * -1.0)
    emb_ortogonal_3 = ia_onnx_service.normalizar_l2(np.roll(emb_query, 2) * -1.0)

    embeddings_path = tmp_path / "plantas_embeddings.npz"
    np.savez_compressed(
        embeddings_path,
        ids_plantas=np.array([1, 2, 3], dtype=np.int64),
        embeddings=np.vstack([emb_ortogonal_1, emb_query, emb_ortogonal_3]),
    )

    db = TestingSessionLocal()
    try:
        planta, confianca, alternativas = ia_onnx_service.identificar_planta_onnx(
            caminho_imagem=img_path,
            db=db,
            model_path=model_path,
            embeddings_path=embeddings_path,
        )
        assert planta.id_planta == 2
        assert confianca >= 95.0
        assert len(alternativas) == 2
        assert all("id_planta" in alt and "confianca" in alt for alt in alternativas)
    finally:
        db.close()
        ia_onnx_service.limpar_cache_onnx()


def test_identificar_planta_onnx_baixa_confianca_rnf07(tmp_path):
    ia_onnx_service.limpar_cache_onnx()
    model_path = _criar_modelo_onnx_minimo(tmp_path / "mock_resnet50.onnx", dim_embedding=8)
    img_path = _criar_imagem_temp(tmp_path, "desconhecida.jpg", cor=(20, 20, 20))
    emb_query = ia_onnx_service.extrair_embedding_resnet50(img_path, model_path=model_path)

    # Embeddings opostos ao da consulta -> similaridade negativa -> baixa confiança (< 60%)
    emb_oposto = -emb_query
    embeddings_path = tmp_path / "plantas_opostas.npz"
    np.savez_compressed(
        embeddings_path,
        ids_plantas=np.array([1, 2, 3], dtype=np.int64),
        embeddings=np.vstack([emb_oposto, emb_oposto, emb_oposto]),
    )

    db = TestingSessionLocal()
    try:
        _, confianca, _ = ia_onnx_service.identificar_planta_onnx(
            caminho_imagem=img_path,
            db=db,
            model_path=model_path,
            embeddings_path=embeddings_path,
        )
        baixa, aviso = ia_onnx_service.avaliar_confianca(confianca)
        assert confianca < 60.0
        assert baixa is True
        assert aviso is not None
    finally:
        db.close()
        ia_onnx_service.limpar_cache_onnx()


def test_rota_identificacoes_com_ia_engine_resnet50_onnx(client, tmp_path, monkeypatch):
    ia_onnx_service.limpar_cache_onnx()
    model_path = _criar_modelo_onnx_minimo(tmp_path / "mock_resnet50.onnx", dim_embedding=8)
    img_ref = _criar_imagem_temp(tmp_path, "ref.jpg", cor=(40, 120, 45))
    emb_ref = ia_onnx_service.extrair_embedding_resnet50(img_ref, model_path=model_path)

    embeddings_path = tmp_path / "indice_rota.npz"
    np.savez_compressed(
        embeddings_path,
        ids_plantas=np.array([1, 2, 3], dtype=np.int64),
        embeddings=np.vstack([emb_ref, -emb_ref, np.roll(emb_ref, 1)]),
    )

    monkeypatch.setenv("IA_ENGINE", "resnet50_onnx")
    monkeypatch.setenv("RESNET50_ONNX_MODEL_PATH", str(model_path))
    monkeypatch.setenv("RESNET50_EMBEDDINGS_PATH", str(embeddings_path))

    buffer = io.BytesIO()
    Image.new("RGB", (250, 250), color=(40, 120, 45)).save(buffer, format="JPEG")
    buffer.seek(0)

    resp = client.post(
        "/identificacoes",
        files={"foto": ("teste_onnx.jpg", buffer.getvalue(), "image/jpeg")},
    )
    assert resp.status_code == 200
    dados = resp.json()
    assert dados["id_planta"] == 1
    assert dados["confianca"] >= 60.0
    assert "ATENÇÃO" in dados["aviso_seguranca"]
    ia_onnx_service.limpar_cache_onnx()
