"""The bot's own phrases, three languages. T2.4 replaces this with the YAML catalogue; keys stay the same.

Counts are put after a colon ("Прийнято файлів: 12") so no phrase needs a plural form.
"""

TEXTS: dict[str, dict[str, str]] = {
    "uk": {
        "choose_tenant": "Для кого ці матеріали?",
        "tenant_chosen": "Гаразд, це для {tenant}.",
        "ack_media": "Прийнято файлів: {n}. Чекаю ще, зберу пост після {minutes} хв тиші.",
        "ack_media_closed": "Прийнято файлів: {n}.",
        "ack_text": "Записала підпис.",
        "ack_voice": "Голосове записала.",
        "batch_finished": "Збір матеріалів завершено. Готую пост.",
        "batch_needs_media": "Потрібне фото або відео. Текст збережено. Додайте файл і напишіть «готово».",
        "batch_closed_without_media": "Добірка закрита без придатного фото чи відео. Текст збережено. Надішліть матеріали з фото або відео новою добіркою.",
        "batch_media_limit": "В одній добірці може бути до {count} файлів. Матеріали збережено. Напишіть «готово». Надішліть матеріали частинами, після кожної пишіть «готово».",
        "media_download_unavailable": "Не вдалося завантажити файл.",
        "media_refused": "{reason} Чернетки з цієї добірки не буде. Решту матеріалів збережено. Якщо добірка ще відкрита, напишіть «готово». Надішліть матеріали з доступним файлом новою добіркою.",
        "batch_media_failed": "Добірку закрито. Чернетки не буде через недоступний файл. Решту матеріалів збережено. Надішліть матеріали з доступним файлом новою добіркою.",
        "voice_unreadable": "Не вдалося розшифрувати голосове. Продовжую без нього.",
        "voice_download_failed": "Не вдалося завантажити голосове. Надішліть його ще раз.",
        "file_not_saved": "Не вдалося зберегти файл. Надішліть його ще раз.",
        "viewer": "У вас немає права надсилати матеріали.",
        "only_one_tenant": "У вас лише один проєкт: {tenant}.",
        "file_too_large": "Файл завеликий для бота (понад {mb} МБ), його поки не прийняла.",
        "hello": "Надсилайте фото, відео, голосові й текст. Змінити проєкт: /tenant",
    },
    "ru": {
        "choose_tenant": "Для кого эти материалы?",
        "tenant_chosen": "Хорошо, это для {tenant}.",
        "ack_media": "Принято файлов: {n}. Жду ещё, соберу пост после {minutes} мин тишины.",
        "ack_media_closed": "Принято файлов: {n}.",
        "ack_text": "Записала подпись.",
        "ack_voice": "Голосовое записала.",
        "batch_finished": "Сбор материалов завершён. Готовлю пост.",
        "batch_needs_media": "Нужно фото или видео. Текст сохранён. Добавьте файл и напишите «готово».",
        "batch_closed_without_media": "В закрытой подборке нет подходящего фото или видео. Текст сохранён. Пришлите материалы с фото или видео новой подборкой.",
        "batch_media_limit": "В одной подборке может быть до {count} файлов. Материалы сохранены. Напишите «готово». Пришлите материалы частями, после каждой напишите «готово».",
        "media_download_unavailable": "Не удалось скачать файл.",
        "media_refused": "{reason} Черновика из этой подборки не будет. Остальные материалы сохранены. Если подборка ещё открыта, напишите «готово». Пришлите материалы с доступным файлом новой подборкой.",
        "batch_media_failed": "Подборка закрыта. Черновика не будет из-за недоступного файла. Остальные материалы сохранены. Пришлите материалы с доступным файлом новой подборкой.",
        "voice_unreadable": "Не удалось расшифровать голосовое. Продолжаю без него.",
        "voice_download_failed": "Не удалось скачать голосовое. Пришлите его ещё раз.",
        "file_not_saved": "Не удалось сохранить файл. Пришлите его ещё раз.",
        "viewer": "У вас нет права присылать материалы.",
        "only_one_tenant": "У вас только один проект: {tenant}.",
        "file_too_large": "Файл слишком большой для бота (больше {mb} МБ), пока не принят.",
        "hello": "Присылайте фото, видео, голосовые и текст. Сменить проект: /tenant",
    },
    "en": {
        "choose_tenant": "Who are these materials for?",
        "tenant_chosen": "Got it, this is for {tenant}.",
        "ack_media": "Files received: {n}. Waiting for more; I will build the post after {minutes} min of quiet.",
        "ack_media_closed": "Files received: {n}.",
        "ack_text": "Caption saved.",
        "ack_voice": "Voice note saved.",
        "batch_finished": "Collection has ended. I’m preparing the post.",
        "batch_needs_media": "Add a photo or video. I’ve saved your text. Send the file, then type «готово».",
        "batch_closed_without_media": "The collection closed without a usable photo or video. I’ve saved your text. Start a new collection with a photo or video.",
        "batch_media_limit": "One collection can have up to {count} files. I’ve saved the materials. Type «готово». Send the materials in smaller groups and type «готово» after each.",
        "media_download_unavailable": "I couldn’t download the file.",
        "media_refused": "{reason} This collection won’t produce a draft. I’ve kept the other materials. If it’s still open, type «готово». Send the materials in a new collection with an accessible copy of the file.",
        "batch_media_failed": "The collection is closed. An unavailable file prevented a draft. I’ve kept the other materials. Send them in a new collection with an accessible copy of the file.",
        "voice_unreadable": "I couldn’t transcribe the voice note. I’ll continue without it.",
        "voice_download_failed": "I couldn’t download the voice note. Please send it again.",
        "file_not_saved": "I couldn’t save the file. Please send it again.",
        "viewer": "You are not allowed to send materials.",
        "only_one_tenant": "You have only one project: {tenant}.",
        "file_too_large": "The file is too large for the bot (over {mb} MB) and was not accepted yet.",
        "hello": "Send photos, videos, voice notes and text. Change project: /tenant",
    },
}


def text(language: str, key: str, **params: object) -> str:
    """Phrase in the person's language; an unknown language falls back to English, an unknown key is a bug."""
    return (TEXTS.get(language) or TEXTS["en"])[key].format(**params)
