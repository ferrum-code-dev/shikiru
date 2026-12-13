from __future__ import annotations

from rich.text import Text

from shikiru.ui.gated_static import GatedStatic
from tests.support.dashboard import WidgetHostApp
from tests.support.render import plain_text
from tests.support.waiting import UI_WAIT_SECONDS, wait_until

ONE_LINE = "alpha 1"
SAME_EXTENT_LINE = "alpha 2"
TWO_LINES = "alpha 1\nbeta"


async def test_identical_rendered_output_is_not_updated() -> None:
    static = GatedStatic(ONE_LINE, markup=False)
    async with WidgetHostApp(static).run_test() as pilot:
        await wait_until(lambda: static.content_size.width > 0, timeout=UI_WAIT_SECONDS)
        assert static.update_if_changed(Text(ONE_LINE)) is True

        assert static.update_if_changed(Text(ONE_LINE)) is False
        await pilot.pause()

        assert plain_text(static.content) == ONE_LINE


async def test_changed_text_is_shown() -> None:
    static = GatedStatic(ONE_LINE, markup=False)
    async with WidgetHostApp(static).run_test() as pilot:
        await wait_until(lambda: static.content_size.width > 0, timeout=UI_WAIT_SECONDS)
        static.update_if_changed(Text(ONE_LINE))

        assert static.update_if_changed(Text(SAME_EXTENT_LINE)) is True
        await pilot.pause()

        assert plain_text(static.content) == SAME_EXTENT_LINE


async def test_a_taller_text_grows_the_widget() -> None:
    static = GatedStatic(ONE_LINE, markup=False)
    async with WidgetHostApp(static).run_test():
        await wait_until(lambda: static.content_size.width > 0, timeout=UI_WAIT_SECONDS)
        static.update_if_changed(Text(ONE_LINE))

        static.update_if_changed(Text(TWO_LINES))

        await wait_until(lambda: static.content_size.height == 2, timeout=UI_WAIT_SECONDS)


async def test_an_unconditional_update_is_shown_even_when_the_output_matches() -> None:
    static = GatedStatic(ONE_LINE, markup=False)
    async with WidgetHostApp(static).run_test():
        await wait_until(lambda: static.content_size.width > 0, timeout=UI_WAIT_SECONDS)
        static.update_if_changed(Text(ONE_LINE))
        static.update(Text(SAME_EXTENT_LINE))

        assert static.update_if_changed(Text(ONE_LINE)) is True


async def test_text_that_differs_only_in_styling_is_updated() -> None:
    static = GatedStatic(ONE_LINE, markup=False)
    async with WidgetHostApp(static).run_test():
        await wait_until(lambda: static.content_size.width > 0, timeout=UI_WAIT_SECONDS)
        static.update_if_changed(Text(ONE_LINE))

        assert static.update_if_changed(Text(ONE_LINE, style="bold red")) is True


async def test_content_with_an_explicit_key_is_skipped_only_while_its_key_holds() -> None:
    static = GatedStatic(ONE_LINE, markup=False)
    async with WidgetHostApp(static).run_test():
        await wait_until(lambda: static.content_size.width > 0, timeout=UI_WAIT_SECONDS)
        assert static.update_if_changed(Text(ONE_LINE), key="first") is True

        assert static.update_if_changed(Text(SAME_EXTENT_LINE), key="first") is False
        assert static.update_if_changed(Text(SAME_EXTENT_LINE), key="second") is True
