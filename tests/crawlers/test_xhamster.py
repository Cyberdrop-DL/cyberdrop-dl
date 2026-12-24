import pytest

from cyberdrop_dl.crawlers.xhamster import _decrypt_url


@pytest.mark.parametrize(
    ("raw_url", "expected_output"),
    [
        (
            "https://video-nss-h.xhcdn.com/whbA7bSVStNwMAGR0FLRXQ==,1765044000/media=hls4/multi=256x144:144p,426x240:240p,854x480:480p,1280x720:720p,1920x1080:1080p/028/229/323/_TPL_.h264.mp4.m3u8",
            "https://video-nss-h.xhcdn.com/whbA7bSVStNwMAGR0FLRXQ==,1765044000/media=hls4/multi=256x144:144p,426x240:240p,854x480:480p,1280x720:720p,1920x1080:1080p/028/229/323/_TPL_.h264.mp4.m3u8",
        ),
        (
            "eEIa0ZOLTbq5ZCkKVYMSsdWg9thMsX3EQ7XdECtvraqUrSyi0Su5Nz8gQm5bG2We4JmYUOuEQKYk-CPuqRRdgXmDnDgzcaM4SIznZSkuq_GbfQXiPvGLC59yi8waSQHhnuQQungwqWChFQiWOYebx9Tcm0MANoD8YHCqclOmopHNPCO4cy9V0lJgF532v7dSEpeTTHsUWYLDFARhqnxa2wOhr2m46ib1KdGWMZzUggi0ApxEw2oggA0DeV0lo-TBcjeWYmitoam6CpPtVb7lRTUhqeBBzEw9PNQ4KpLLfk11Nu9",
            "https://video-nss-h.xhcdn.com/621SMbc0P-X1PQ0dSTaCZg==,1796853600/media=hls4/multi=256x144:144p:,426x240:240p:,854x480:480p:,1280x720:720p.7700b:,1920x1080:1080p.7700b:,3840x2160:2160p.7700b:/031/450/559/_TPL_.av1.mp4.m3u8",
        ),
        (
            "Rrz_9yT8-kyr7AVcX-rUdJR0cZXFnx6KrlmKLnE5dryMxOnVgtkhyAxiIq5GwTg0EFKEGdWHKtJ6vkBHLH_J-6KEML_RpxI7Oklt9JUxMkjkUeTeOPuV3TyfCzFl3xHPR2cJaWnxLbFYsy13oPB6E3N47lAsZufCytJaUzmmL-zR29ike6pC9yGVpNmkousQp4dHrsiQG62oZTBu8RwV74nVehlzyn62VzIMbMb2i0h2MzdPkbMDoQYBTMYR4HPiD-87C5yQGBaleP7J4yUsGp9",
            "https://video-nss-h.xhcdn.com/E2pU_Zd3Yd1CE3cQsn2qAQ==,1796853600/media=hls4/multi=256x144:144p:,426x240:240p:,854x480:480p:,1280x720:720p:,1920x1080:1080p:,3840x2160:2160p:/031/450/559/_TPL_.av1.mp4.m3u8",
        ),
        (
            "T_qaoHbCp-0LvzBtaLujrk2nOGWNCXXDDunCcvPMer5mJ7IxozmzlxBXQkkuTpvtQ8x5A4ArkaBC2ZJ35aDCpPlKvwU43B1vIb1GWACdrcudldcfUK15dGtoIHGmMyVU19_m7zoBsN28LjuT-ZxF-A7wzGwR_Ei_0EFntWna0uUQf0QBWfkUuiBiOi_Yj7_ZBgdwtgCdTTC91vOOUkbwGxjV2Zw9b-ZKppyBRRzcc9o8GYb53llltghI4RfKh45hkCk5oQtBNpj-x5H1",
            "https://video-nss-h.xhcdn.com/1iEC-KbD5L_EeArjgpXRsQ==,1796853600/media=hls4/multi=256x144:144p,426x240:240p,854x480:480p,1280x720:720p,1920x1080:1080p,3840x2160:2160p/031/450/559/_TPL_.h264.mp4.m3u8",
        ),
        (
            "ALM-Wc7BHN5m7GzzCVnL3dREJvIR8nIP4XTJYGBk6PwkJv3zq5dPOKRD324N9U80OS5UNffaXwrLD6EwSDx0PooLlqU-iV3kZwU60usIk-qfqoGNiGG3sCkxtljmcSUy9S5zQAM9o00SaQ0RXVSMrOCxfS0_iC2CnkyWsIoSmguX7pRRpGp0pKsD0sNSKaSXUpnwOvpH3YlFEKHF_f-3cHh5qBD5YjJFWEnMdclosxxESpcWtQoqUhLGphfrGn12BueRbjMq6tNobIE",
            "https://video-nss-h.xhcdn.com/1iEC-KbD5L_EeArjgpXRsQ==,1796853600/media=hls4/multi=256x144:144p,426x240:240p,854x480:480p,1280x720:720p,1920x1080:1080p,3840x2160:2160p/031/450/559/144p.h264.mp4.m3u8",
        ),
    ],
)
def test_decrypt_url(raw_url: str, expected_output: str) -> None:
    result = _decrypt_url(raw_url)
    assert result == expected_output
