"""Folder-library covers read back from scraped art on disk, and served safely."""
from __future__ import annotations

import os
import threading
from http.server import ThreadingHTTPServer

import pytest
import requests

from romarr import folder_covers
from romarr.app import ROMarr, make_handler
from romarr.libraries import FolderConfig, FolderLibrary, Game

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


def write(path, data=b"rom"):
    """Create `path` and its folders with `data`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def gamelist(folder, *games):
    """Write an EmulationStation gamelist.xml with `(path, tag, art)` entries."""
    body = "".join(f"<game><path>{p}</path><{tag}>{art}</{tag}></game>" for p, tag, art in games)
    write(folder / "gamelist.xml", f"<?xml version='1.0'?><gameList>{body}</gameList>".encode())


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "roms"
    root.mkdir()
    return root


def find(root, launch):
    return folder_covers.CoverIndex().find(launch, root, root / "downloaded_media")


def test_legacy_images_folder_thumb_is_found(lib):
    rom = write(lib / "snes" / "Super Game (USA).sfc")
    art = write(lib / "snes" / "images" / "Super Game (USA)-thumb.png", PNG)
    assert find(lib, rom) == art.resolve()


def test_esde_downloaded_media_cover_is_found(lib):
    rom = write(lib / "snes" / "Super Game (USA).sfc")
    art = write(lib / "downloaded_media" / "snes" / "covers" / "Super Game (USA).jpg", JPG)
    assert find(lib, rom) == art.resolve()


def test_gamelist_points_at_art_named_any_way(lib):
    rom = write(lib / "gba" / "Pocket Game.gba")
    art = write(lib / "gba" / "media" / "box2d" / "pocket.png", PNG)
    gamelist(lib / "gba", ("./Pocket Game.gba", "thumbnail", "./media/box2d/pocket.png"))
    assert find(lib, rom) == art.resolve()


def test_game_folder_is_matched_by_its_folder_name(lib):
    launch = write(lib / "psx" / "Disc Game" / "Disc Game.cue")
    write(lib / "psx" / "Disc Game" / "Disc Game.bin")
    art = write(lib / "psx" / "images" / "box.png", PNG)
    gamelist(lib / "psx", ("./Disc Game", "image", "./images/box.png"))
    assert find(lib, launch) == art.resolve()
    folder_art = write(lib / "downloaded_media" / "psx" / "covers" / "Disc Game.png", PNG)
    (lib / "psx" / "gamelist.xml").unlink()
    assert find(lib, launch) == folder_art.resolve()


def test_no_art_is_none(lib):
    rom = write(lib / "snes" / "Plain.sfc")
    assert find(lib, rom) is None


@pytest.mark.parametrize("pointer", ["../../outside.png", "../../../outside.png"])
def test_gamelist_traversal_is_refused(lib, pointer):
    write(lib.parent / "outside.png", PNG)
    rom = write(lib / "snes" / "Game.sfc")
    gamelist(lib / "snes", ("./Game.sfc", "thumbnail", pointer))
    assert find(lib, rom) is None


def test_gamelist_absolute_path_outside_roots_is_refused(lib):
    outside = write(lib.parent / "elsewhere" / "secret.png", PNG)
    rom = write(lib / "snes" / "Game.sfc")
    gamelist(lib / "snes", ("./Game.sfc", "thumbnail", str(outside)))
    assert find(lib, rom) is None


def test_gamelist_pointing_at_a_non_image_is_refused(lib):
    write(lib / "snes" / "notes.txt", b"not art")
    rom = write(lib / "snes" / "Game.sfc")
    gamelist(lib / "snes", ("./Game.sfc", "thumbnail", "./notes.txt"))
    assert find(lib, rom) is None


def test_symlink_escaping_the_library_is_refused(lib):
    outside = write(lib.parent / "outside.png", PNG)
    rom = write(lib / "snes" / "Game.sfc")
    link = lib / "snes" / "images" / "Game-thumb.png"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert find(lib, rom) is None


def test_gamelist_with_doctype_is_ignored(lib):
    rom = write(lib / "snes" / "Game.sfc")
    write(lib / "snes" / "art.png", PNG)
    write(lib / "snes" / "gamelist.xml",
          b"<!DOCTYPE x [<!ENTITY e SYSTEM 'file:///etc/passwd'>]>"
          b"<gameList><game><path>./Game.sfc</path><thumbnail>./art.png</thumbnail></game></gameList>")
    assert find(lib, rom) is None


def test_read_image_rejects_bytes_that_are_not_an_image(lib):
    fake = write(lib / "snes" / "images" / "Game-thumb.png", b"<html>not a png</html>")
    assert folder_covers.read_image(fake, (lib.resolve(),)) is None
    real = write(lib / "snes" / "images" / "Other-thumb.png", PNG)
    assert folder_covers.read_image(real, (lib.resolve(),)) == (PNG, "image/png")


def test_new_art_is_seen_after_the_directory_changes(lib):
    index = folder_covers.CoverIndex()
    rom = write(lib / "snes" / "Game.sfc")
    (lib / "snes" / "images").mkdir()
    assert index.find(rom, lib, lib / "downloaded_media") is None
    art = write(lib / "snes" / "images" / "Game-thumb.png", PNG)
    stamp = (lib / "snes" / "images").stat().st_mtime_ns + 10_000_000
    os.utime(lib / "snes" / "images", ns=(stamp, stamp))
    assert index.find(rom, lib, lib / "downloaded_media") == art.resolve()


# -- service and HTTP --------------------------------------------------------

def make_service(tmp_path, lib, games):
    """A ROMarr with one folder library at `lib` holding `games`."""
    service = ROMarr({"ROMARR_DATA": str(tmp_path / "state.json"),
                      "ROMARR_API_KEY": "covers-test-key"})
    service.game_libraries = [({"id": "folder", "name": "Folder", "type": "folder",
                                "path": str(lib)},
                               FolderLibrary(FolderConfig(root=str(lib))))]
    service._library_cache = (games, 0, "")
    return service


def folder_game(path, name=None):
    return Game(str(path), name or path.stem, platform="snes", source="Folder",
                library_id="folder", file_name=path.name, local_path=str(path))


def test_library_view_gives_folder_games_a_keyed_cover_url(tmp_path, lib):
    with_art = write(lib / "snes" / "Art.sfc")
    write(lib / "snes" / "images" / "Art-thumb.png", PNG)
    without = write(lib / "snes" / "Bare.sfc")
    server_game = Game("romm-1", "Server", platform="snes", cover="https://romm/cover.png",
                       source="Folder", library_id="folder")
    service = make_service(tmp_path, lib, [folder_game(with_art), folder_game(without), server_game])
    items = {row["name"]: row for row in service.library_view(limit=10)["items"]}
    cover = items["Art"]["cover"]
    assert cover.startswith(f"/api/v1/library/cover?key={folder_covers.cover_key(str(with_art))}&v=")
    assert str(lib) not in cover and "Art.sfc" not in cover
    assert items["Bare"]["cover"] == ""
    assert items["Server"]["cover"] == "https://romm/cover.png"


def test_stored_provider_cover_is_the_fallback(tmp_path, lib):
    rom = write(lib / "snes" / "Known Game (USA).sfc")
    service = make_service(tmp_path, lib, [folder_game(rom)])
    service.store.set_game_identity("snes", "Known Game (USA)",
                                    {"title": "Known Game", "cover_url": "https://images.igdb.com/x.jpg"})
    [row] = service.library_view(limit=10)["items"]
    assert row["cover"] == "https://images.igdb.com/x.jpg"
    service.store.set_game_identity("snes", "Known Game (USA)",
                                    {"title": "Known Game", "cover_url": "javascript:alert(1)"})
    [row] = service.library_view(limit=10)["items"]
    assert row["cover"] == ""


def test_cover_endpoint_serves_art_by_key_only_and_needs_auth(tmp_path, lib):
    rom = write(lib / "snes" / "Art.sfc")
    write(lib / "snes" / "images" / "Art-thumb.png", PNG)
    bare = write(lib / "snes" / "Bare.sfc")
    service = make_service(tmp_path, lib, [folder_game(rom), folder_game(bare)])
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service)) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/api/v1/library/cover"
        key = folder_covers.cover_key(str(rom))
        try:
            assert requests.get(url, params={"key": key}, timeout=4).status_code == 401
            with requests.Session() as client:
                client.headers["X-Api-Key"] = "covers-test-key"
                ok = client.get(url, params={"key": key}, timeout=4)
                assert ok.status_code == 200
                assert ok.content == PNG and ok.headers["Content-Type"].startswith("image/png")
                for bad in (folder_covers.cover_key(str(bare)), "0" * 20, str(rom),
                            "../../etc/passwd", ""):
                    assert client.get(url, params={"key": bad}, timeout=4).status_code == 404
        finally:
            server.shutdown()


# -- provider lookups ----------------------------------------------------------

class FakeMetadata:
    """A metadata provider that knows one title and records what it was asked."""

    def __init__(self, known):
        self.known = known
        self.asked = []

    def can_identify(self):
        return True

    def identify(self, *, filename="", platform="", verification=None):
        from romarr.metadata import GameInfo, clean_title
        term = clean_title(filename)
        self.asked.append((term, platform))
        if term in self.known:
            return GameInfo(title=term, cover_url=self.known[term])
        return GameInfo()


@pytest.mark.parametrize(("name", "file_name", "path", "expected"), [
    ("Forza Horizon 2 - Xbox 360 (2014) [JTAG-RGH]", "default.xex",
     "/r/xbox360/Forza Horizon 2 - Xbox 360 (2014) [JTAG-RGH]/default.xex",
     "Forza Horizon 2 (2014) [JTAG-RGH].dir"),
    ("Sonic the Hedgehog", "Sonic the Hedgehog.iso", "/r/xbox360/Sonic the Hedgehog.iso",
     "Sonic the Hedgehog.iso"),
    ("Xbox 360 Arcade Pack", "a.iso", "/r/xbox360/Xbox 360 Arcade Pack/a.iso",
     "Xbox 360 Arcade Pack.dir"),
])
def test_lookup_filename_drops_a_trailing_platform_name_only(name, file_name, path, expected):
    assert folder_covers.lookup_filename(name, file_name, path, "xbox360") == expected


def test_lookup_queue_is_bounded_and_deduplicated():
    gate = threading.Event()
    seen = []
    worker = folder_covers.CoverLookup(lambda job: (gate.wait(2), seen.append(job["n"])),
                                       pause=0, max_pending=2)
    assert worker.request("a", {"n": "a"})
    folder_covers.time.sleep(0.05)        # "a" is now running
    assert not worker.request("a", {"n": "a"})
    assert worker.request("b", {"n": "b"}) and worker.request("c", {"n": "c"})
    assert not worker.request("d", {"n": "d"})
    gate.set()
    assert worker.wait(3)
    assert seen == ["a", "b", "c"]


def test_missing_cover_is_looked_up_once_and_stored_durably(tmp_path, lib):
    sonic = write(lib / "xbox360" / "Sonic the Hedgehog.iso")
    forza = write(lib / "xbox360" / "Forza Horizon 2 - Xbox 360 (2014)" / "default.iso")
    unknown = write(lib / "xbox360" / "Nobody Knows.iso")
    games = [Game(str(p), n, platform="xbox360", source="Folder", library_id="folder",
                  file_name=p.name, local_path=str(p))
             for p, n in ((sonic, "Sonic the Hedgehog"),
                          (forza, "Forza Horizon 2 - Xbox 360 (2014)"),
                          (unknown, "Nobody Knows"))]
    service = make_service(tmp_path, lib, games)
    service.metadata = FakeMetadata({"Sonic the Hedgehog": "https://img/sonic.jpg",
                                     "Forza Horizon 2": "https://img/forza.jpg"})
    first = {r["name"]: r["cover"] for r in service.library_view(limit=10)["items"]}
    assert set(first.values()) == {""}           # the page never waits
    assert service._cover_lookups.wait(5)
    second = {r["name"]: r["cover"] for r in service.library_view(limit=10)["items"]}
    assert second == {"Sonic the Hedgehog": "https://img/sonic.jpg",
                      "Forza Horizon 2 - Xbox 360 (2014)": "https://img/forza.jpg",
                      "Nobody Knows": ""}
    assert service.store.game_meta("xbox360", "default") == {}   # no launch-file key
    asked = [term for term, _ in service.metadata.asked]
    assert sorted(asked) == ["Forza Horizon 2", "Nobody Knows", "Sonic the Hedgehog"]

    # A restart reads the same state file: no provider is asked again,
    # neither for the hits nor for the miss.
    again = make_service(tmp_path, lib, games)
    again.metadata = FakeMetadata({})
    third = {r["name"]: r["cover"] for r in again.library_view(limit=10)["items"]}
    assert third == second
    assert again.metadata.asked == []


def test_art_on_disk_wins_and_skips_the_provider(tmp_path, lib):
    rom = write(lib / "snes" / "Art.sfc")
    write(lib / "snes" / "images" / "Art-thumb.png", PNG)
    service = make_service(tmp_path, lib, [folder_game(rom)])
    service.metadata = FakeMetadata({"Art": "https://img/art.jpg"})
    [row] = service.library_view(limit=10)["items"]
    assert row["cover"].startswith("/api/v1/library/cover?key=")
    assert service.metadata.asked == []
