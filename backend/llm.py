from dotenv import load_dotenv
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_groq import ChatGroq

load_dotenv()


def get_llm(model: str = "llama-3.1-8b-instant", temperature: float = 0.1):
    return ChatGroq(
        model=model,
        temperature=temperature,
    )


def quick_prompt(prompt: str, system: str | None = None, model: str = "llama-3.1-8b-instant") -> str:
    llm = get_llm(model)
    messages: list[BaseMessage] = []
    if system:
        messages.append(SystemMessage(content=system))
    messages.append(HumanMessage(content=prompt))
    response = llm.invoke(messages)
    return response.text
