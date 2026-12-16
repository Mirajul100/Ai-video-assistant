import json
import unittest
from unittest.mock import patch

from langchain_core.runnables import RunnableLambda

import core.summerize as summerize


class QuestionGenerationTests(unittest.TestCase):
    def test_empty_material_questions_trigger_focused_generation(self):
        responses = iter([
            json.dumps({
                "title": "Photosynthesis",
                "summary": "Plants convert light into chemical energy.",
                "key_points": [],
                "questions": [],
            }),
            json.dumps({
                "questions": [
                    "How does light energy become chemical energy in plants?"
                ],
            }),
        ])
        model = RunnableLambda(lambda _prompt: next(responses))

        with patch.object(summerize, "get_llm", return_value=model):
            materials = summerize.generate_lesson_materials(
                "Plants convert light into chemical energy through photosynthesis."
            )

        self.assertEqual(
            materials.questions,
            ["How does light energy become chemical energy in plants?"],
        )


if __name__ == "__main__":
    unittest.main()
