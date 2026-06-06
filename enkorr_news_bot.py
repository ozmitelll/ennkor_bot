import asyncio
import logging
import re
from datetime import datetime
import feedparser
import aiohttp
from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import TelegramError
from typing import List, Dict, Optional
import json
import os

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Абсолютний шлях до файлу з ID — незалежно від робочої директорії при запуску
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


class EnkorrNewsBot:
    def __init__(self, bot_token: str, chat_id: str, message_thread_id: int):
        self.bot = Bot(token=bot_token)
        self.chat_id = chat_id
        self.message_thread_id = message_thread_id
        self.rss_url = "https://enkorr.ua/uk/rss/all.xml"
        self.posted_news_file = os.path.join(SCRIPT_DIR, "posted_news.json")
        self.posted_news_list, self.posted_news_ids = self.load_posted_news()

    @staticmethod
    def extract_news_id(url: str) -> str:
        """Витягує числовий ID з URL — стабільний навіть при зміні slug"""
        match = re.search(r'/(\d+)(?:/|$)', url)
        return match.group(1) if match else url

    def load_posted_news(self) -> tuple:
        """Завантажує список опублікованих новин, повертає (list, set)"""
        if os.path.exists(self.posted_news_file):
            try:
                with open(self.posted_news_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                # Міграція: якщо збережені повні URL — конвертуємо в числові ID
                normalized = [self.extract_news_id(item) for item in data]
                ordered = list(dict.fromkeys(normalized))  # дедуплікація зі збереженням порядку
                return ordered, set(ordered)
            except Exception as e:
                logger.error(f"Помилка завантаження posted_news: {e}")
                return [], set()
        return [], set()

    def save_posted_news(self):
        """Зберігає список опублікованих новин"""
        try:
            with open(self.posted_news_file, 'w', encoding='utf-8') as f:
                json.dump(self.posted_news_list, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Помилка збереження posted_news: {e}")

    async def fetch_rss(self) -> Optional[str]:
        """Завантажує RSS feed"""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(self.rss_url, timeout=30) as response:
                    if response.status == 200:
                        return await response.text()
                    else:
                        logger.error(f"Помилка завантаження RSS: статус {response.status}")
                        return None
        except Exception as e:
            logger.error(f"Помилка при завантаженні RSS: {e}")
            return None

    def parse_rss(self, rss_content: str) -> List[Dict]:
        """Парсить RSS та повертає список нових новин"""
        try:
            feed = feedparser.parse(rss_content)
            news_items = []

            for entry in feed.entries:
                # Числовий ID — стабільний навіть при зміні slug в URL
                news_id = self.extract_news_id(entry.get('guid', entry.get('link', '')))

                if news_id in self.posted_news_ids:
                    continue

                description = self.clean_html(entry.get('description', ''))
                if len(description) > 300:
                    description = description[:297] + "..."

                news_items.append({
                    'id': news_id,
                    'title': entry.get('title', 'Без заголовка'),
                    'link': entry.get('link', ''),
                    'description': description,
                    'pub_date': entry.get('published', ''),
                    'category': entry.get('category', 'Новини')
                })

            return news_items

        except Exception as e:
            logger.error(f"Помилка парсингу RSS: {e}")
            return []

    def clean_html(self, text: str) -> str:
        """Очищує HTML теги з тексту"""
        text = re.sub('<[^<]+?>', '', text)
        text = re.sub(r'<!\[CDATA\[|\]\]>', '', text)
        text = re.sub(r'\s+', ' ', text).strip()
        return text

    def format_news_message(self, news: Dict) -> str:
        """Форматує новину для Telegram"""
        title = self.escape_markdown(news['title'])
        description = self.escape_markdown(news['description'])
        return f"*{title}*\n\n_{description}_\n\n"

    def escape_markdown(self, text: str) -> str:
        """Екранує спеціальні символи для MarkdownV2"""
        special_chars = ['_', '*', '[', ']', '(', ')', '~', '`', '>', '#', '+', '-', '=', '|', '{', '}', '.', '!']
        for char in special_chars:
            text = text.replace(char, f'\\{char}')
        return text

    async def post_news(self, news: Dict) -> bool:
        """Публікує новину в Telegram групі"""
        try:
            await self.bot.send_message(
                chat_id=self.chat_id,
                text=self.format_news_message(news),
                parse_mode=ParseMode.MARKDOWN_V2,
                message_thread_id=self.message_thread_id,
                disable_web_page_preview=True
            )
            logger.info(f"Опубліковано новину: {news['title']}")
            return True
        except TelegramError as e:
            logger.error(f"Telegram помилка при публікації '{news['title']}': {e}")
            return False
        except Exception as e:
            logger.error(f"Помилка при публікації '{news['title']}': {e}")
            return False

    async def check_and_post_news(self):
        """Перевіряє RSS та публікує нові новини"""
        logger.info("Перевірка нових новин...")

        rss_content = await self.fetch_rss()
        if not rss_content:
            logger.warning("Не вдалося завантажити RSS")
            return

        news_items = self.parse_rss(rss_content)

        if not news_items:
            logger.info("Нових новин не знайдено")
            return

        logger.info(f"Знайдено {len(news_items)} нових новин")

        # Публікуємо від старіших до новіших
        news_items.reverse()

        posted_count = 0
        for news in news_items:
            success = await self.post_news(news)
            if success:
                self.posted_news_ids.add(news['id'])
                self.posted_news_list.append(news['id'])
                posted_count += 1
                await asyncio.sleep(2)

        if posted_count > 0:
            # Зберігаємо останні 1000 (найновіші — в кінці списку)
            if len(self.posted_news_list) > 1000:
                self.posted_news_list = self.posted_news_list[-1000:]
                self.posted_news_ids = set(self.posted_news_list)
            self.save_posted_news()
            logger.info(f"Успішно опубліковано {posted_count} новин")

    async def run(self, check_interval: int = 300):
        logger.info("Бот запущено!")
        logger.info(f"Інтервал перевірки: {check_interval} секунд")
        logger.info(f"Файл стану: {self.posted_news_file}")

        await self.check_and_post_news()

        while True:
            try:
                await asyncio.sleep(check_interval)
                await self.check_and_post_news()
            except KeyboardInterrupt:
                logger.info("Зупинка бота...")
                break
            except Exception as e:
                logger.error(f"Помилка в головному циклі: {e}")
                await asyncio.sleep(60)


async def main():
    BOT_TOKEN = "8599698764:AAFSVdd7eyf5o6zY_9XuYWJtCBiGO9n0X18"
    CHAT_ID = "-1003519747858"
    MESSAGE_THREAD_ID = 11
    CHECK_INTERVAL = 300

    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        logger.error("Помилка: Встановіть BOT_TOKEN у коді!")
        return

    if CHAT_ID == "YOUR_CHAT_ID_HERE":
        logger.error("Помилка: Встановіть CHAT_ID у коді!")
        return

    bot = EnkorrNewsBot(
        bot_token=BOT_TOKEN,
        chat_id=CHAT_ID,
        message_thread_id=MESSAGE_THREAD_ID
    )

    await bot.run(check_interval=CHECK_INTERVAL)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Бот зупинено користувачем")
