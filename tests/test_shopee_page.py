from offers.collector import SHOPEE_PAGES, shopee_page


def test_pagina_da_shopee_gira_a_cada_ciclo():
    paginas = [shopee_page(45, now=i * 45 * 60) for i in range(SHOPEE_PAGES * 2)]
    assert paginas == [1, 2, 3, 4, 5, 1, 2, 3, 4, 5]
    assert shopee_page(10, now=0) == 1
